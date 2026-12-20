"""唯一后端调度内核：3 模式动作注册表、唯一活跃任务槽、取消收尾保护与分步确认超时兜底。"""

from __future__ import annotations

import os
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from core import applog, i18n

from .events import EventHub
from .protocol import (
    ERR_ASK_EXPIRED,
    ERR_BUSY,
    ERR_INTERNAL,
    ERR_INVALID_ARGS,
    ERR_UNKNOWN_ACTION,
    MODE_DIRECT,
    MODE_LONG_TASK,
    MODE_SERIAL,
    VALID_MODES,
    err_envelope,
    ok_envelope,
)

# 交互式等待确认默认超时（秒）：无活跃界面或无人应答时的安全中止兜底
DEFAULT_ASK_TIMEOUT_S = 180.0

# 路径范围判断使用一个保守的全局哨兵。范围未知时必须继续互斥，
# 只有调用方明确给出且互不包含的路径范围才允许读操作穿透长任务。
_GLOBAL_SCOPE = "*"
ScopeResolver = Callable[[dict[str, Any]], Iterable[str] | None]


def _normalize_scope_path(raw: Any) -> str | None:
    """把一个范围值归一为可比较的绝对路径。"""
    text = str(raw or "").strip()
    if not text:
        return None
    if text == _GLOBAL_SCOPE:
        return _GLOBAL_SCOPE
    try:
        return os.path.normcase(os.path.normpath(os.path.abspath(text)))
    except (OSError, ValueError, TypeError):
        return None


def _resolve_scope(resolver: ScopeResolver | None, args: dict[str, Any]) -> tuple[str, ...]:
    """解析任务或请求范围，无法确定时返回全局范围。"""
    if resolver is None:
        return (_GLOBAL_SCOPE,)
    try:
        raw_values = resolver(dict(args))
    except Exception:  # noqa: BLE001 - 范围判断失败必须保持安全互斥
        return (_GLOBAL_SCOPE,)
    if isinstance(raw_values, (str, bytes)):
        raw_values = [raw_values]
    if raw_values is None:
        return (_GLOBAL_SCOPE,)
    values: list[str] = []
    try:
        for raw in raw_values:
            value = _normalize_scope_path(raw)
            if value == _GLOBAL_SCOPE:
                return (_GLOBAL_SCOPE,)
            if value and value not in values:
                values.append(value)
    except Exception:  # noqa: BLE001 - malformed scope must stay conservative
        return (_GLOBAL_SCOPE,)
    return tuple(values) if values else (_GLOBAL_SCOPE,)


def _scopes_overlap(left: Iterable[str], right: Iterable[str]) -> bool:
    """判断两个路径范围是否相交，父目录和子目录视为相交。"""
    left_values = tuple(left)
    right_values = tuple(right)
    if not left_values or not right_values:
        return True
    if _GLOBAL_SCOPE in left_values or _GLOBAL_SCOPE in right_values:
        return True
    for lhs in left_values:
        for rhs in right_values:
            if lhs == rhs:
                return True
            if lhs.startswith(rhs + os.sep) or rhs.startswith(lhs + os.sep):
                return True
    return False


@dataclass
class PendingAsk:
    """目录迁移等交互式长任务挂起等待用户决策的上下文。"""

    ask_id: int
    task_id: str
    kind: str
    payload: dict[str, Any]
    created_at: float
    timeout_s: float
    event: threading.Event = field(default_factory=threading.Event)
    answer: str | None = None

    def to_dict(self) -> dict[str, Any]:
        # 同时在顶层平铺 payload 字段与 askId，确保重连首帧与实时 migrate-dir-ask 事件结构完全一致
        return {
            **dict(self.payload),
            "askId": self.ask_id,
            "ask_id": self.ask_id,
            "task_id": self.task_id,
            "kind": self.kind,
            "payload": dict(self.payload),
            "created_at": self.created_at,
            "timeout_s": self.timeout_s,
        }


@dataclass
class ActiveTask:
    """全局唯一活跃长任务槽位记录。"""

    task_id: str
    action: str
    kind: str
    source: str
    state: str  # running | waiting_ask | cancelling
    cancel_event: threading.Event
    started_at: float
    progress: dict[str, Any] = field(default_factory=dict)
    scope: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "action": self.action,
            "kind": self.kind,
            "source": self.source,
            "state": self.state,
            "started_at": self.started_at,
            "progress": dict(self.progress),
            "scope": list(self.scope),
        }


# 长任务业务终态事件：由 TaskContext 暂存，待调度器在锁内释放活跃槽位后再广播，
# 保证任何客户端收到终态事件时后端槽位必定已空闲（如目录迁移队列立刻衔接下一项）。
_TERMINAL_TASK_EVENTS = frozenset(
    {
        "scan-done",
        "scan-error",
        "scan-cancelled",
        "settings-applied",
        "delete-done",
        "migrate-dir-done",
        "migrate-dir-restore-done",
        "link-find-done",
        "mft-proc-test-done",
        "mft-proc-test-error",
        "mft-proc-test-cancelled",
    }
)


class TaskContext:
    """注入到每个长任务执行函数的受控上下文句柄。"""

    def __init__(
        self,
        scheduler: "BackendScheduler",
        task: ActiveTask,
    ) -> None:
        self._scheduler = scheduler
        self._task = task
        self._deferred_events: list[tuple[str, dict[str, Any]]] = []

    @property
    def task_id(self) -> str:
        return self._task.task_id

    @property
    def source(self) -> str:
        return self._task.source

    @property
    def cancel_event(self) -> threading.Event:
        return self._task.cancel_event

    def is_cancelled(self) -> bool:
        return self._task.cancel_event.is_set()

    def update_progress(self, progress: dict[str, Any]) -> None:
        self._scheduler._update_task_progress(self._task.task_id, progress)

    def emit(self, event: str, payload: dict[str, Any] | None = None) -> None:
        data = dict(payload or {})
        data.setdefault("task_id", self._task.task_id)
        data.setdefault("source", self._task.source)
        ev_name = str(event)
        if ev_name in _TERMINAL_TASK_EVENTS:
            self._deferred_events.append((ev_name, data))
            return
        self._scheduler.hub.emit(ev_name, data)

    def ask_user(
        self,
        kind: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout_s: float = DEFAULT_ASK_TIMEOUT_S,
    ) -> str:
        return self._scheduler._ask_user(
            self._task.task_id,
            kind,
            dict(payload or {}),
            timeout_s=timeout_s,
        )


_QUIET_SERIAL_ACTIONS = frozenset(
    {
        "settings.set_window_size",
        "settings.set_tool_panel",
        "settings.set_tool_panel_width",
        "settings.sync_tool_panel_state",
        "compare.preheat_status",
        "compare.cache_status",
    }
)


@dataclass(slots=True)
class _ActionSpec:
    name: str
    mode: str
    handler: Callable[..., Any]
    task_kind: str = ""
    allow_while_busy: bool = False
    precheck: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None
    scope_resolver: ScopeResolver | None = None
    busy_scope_resolver: ScopeResolver | None = None


class BackendScheduler:
    """唯一后端执行调度器。"""

    def __init__(
        self,
        hub: EventHub,
        *,
        on_no_gui_ask: Callable[[dict[str, Any]], None] | None = None,
        status_extra_provider: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.hub = hub
        self._on_no_gui_ask = on_no_gui_ask
        self._status_extra_provider = status_extra_provider
        self._actions: dict[str, _ActionSpec] = {}

        # 短业务锁：保护串行动作与长任务占位切换，绝不在锁内跑耗时任务
        self._biz_lock = threading.Lock()
        # 状态锁：保护活跃任务槽、等待确认与可中断搜索钩子（直通控制操作仅拿此极短锁）
        self._state_lock = threading.Lock()
        self._active_task: ActiveTask | None = None
        self._pending_ask: PendingAsk | None = None
        self._ask_seq = 0
        self._active_interrupt: Callable[[], None] | None = None

    def register(
        self,
        name: str,
        mode: str,
        handler: Callable[..., Any],
        *,
        task_kind: str = "",
        allow_while_busy: bool = False,
        precheck: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
        scope_resolver: ScopeResolver | None = None,
        busy_scope_resolver: ScopeResolver | None = None,
    ) -> None:
        if mode not in VALID_MODES:
            raise ValueError(f"invalid action mode: {mode}")
        key = str(name or "").strip()
        if not key:
            raise ValueError("action name must not be empty")
        self._actions[key] = _ActionSpec(
            name=key,
            mode=mode,
            handler=handler,
            task_kind=task_kind or key,
            allow_while_busy=bool(allow_while_busy),
            precheck=precheck,
            scope_resolver=scope_resolver,
            busy_scope_resolver=busy_scope_resolver,
        )

    def set_serial_interrupt(self, fn: Callable[[], None] | None) -> None:
        """为当前执行中的串行搜索注册轻量中断钩子，供直通取消调用。"""
        with self._state_lock:
            self._active_interrupt = fn

    def get_status(self) -> dict[str, Any]:
        """直通读取后端完整状态快照（也用作 SSE 连接首帧）。"""
        with self._state_lock:
            task = self._active_task.to_dict() if self._active_task is not None else None
            ask = self._pending_ask.to_dict() if self._pending_ask is not None else None
        out: dict[str, Any] = {
            "busy": task is not None,
            "active_task": task,
            "pending_ask": ask,
            "gui_clients": self.hub.gui_subscriber_count(),
        }
        if self._status_extra_provider is not None:
            try:
                extra = self._status_extra_provider()
                if isinstance(extra, dict):
                    out.update(extra)
            except Exception as exc:  # noqa: BLE001
                applog.warn(f"status extra provider failed: {exc}")
        return out

    def is_idle(self) -> bool:
        with self._state_lock:
            return self._active_task is None

    def get_pending_ask(self, ask_id: int | None = None) -> dict[str, Any] | None:
        """只读获取当前等待确认的询问上下文；若已过期或编号不匹配返回 None。"""
        with self._state_lock:
            ask = self._pending_ask
            if ask is None:
                return None
            if ask_id is not None and int(ask_id or 0) != ask.ask_id:
                return None
            return ask.to_dict()

    def _busy_error(self, task: ActiveTask) -> dict[str, Any]:
        return err_envelope(
            ERR_BUSY,
            i18n.t(
                "当前有任务正在执行，请等待其完成或先取消。",
                "Another task is currently running. Wait for it to finish or cancel it first.",
            ),
            details={"active_task": task.to_dict()},
        )

    def dispatch(
        self,
        action: str,
        args: dict[str, Any] | None = None,
        *,
        lang: str | None = None,
        source: str = "gui",
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """按 3 模式注册表统一派发一个后端动作。"""
        spec = self._actions.get(str(action or "").strip())
        if spec is None:
            return err_envelope(
                ERR_UNKNOWN_ACTION,
                f"Unknown action: {action}",
                details={"action": action},
            )
        payload = dict(args or {})
        req_lang = lang or i18n.get_lang()

        if spec.mode == MODE_DIRECT:
            return self._run_direct(spec, payload, req_lang, source=source)
        if spec.mode == MODE_SERIAL:
            return self._run_serial(spec, payload, req_lang, source=source)
        return self._start_long_task(spec, payload, req_lang, source=source, task_id=task_id)

    def _run_direct(
        self, spec: _ActionSpec, args: dict[str, Any], req_lang: str, *, source: str = "gui"
    ) -> dict[str, Any]:
        try:
            call_args = dict(args)
            call_args["_source"] = source
            with i18n.lang_scope(req_lang):
                res = spec.handler(call_args)
            return self._normalize_result(res)
        except Exception as exc:  # noqa: BLE001
            applog.exception(f"direct action failed: {spec.name}", exc)
            return err_envelope(ERR_INTERNAL, str(exc))

    def _run_serial(
        self,
        spec: _ActionSpec,
        args: dict[str, Any],
        req_lang: str,
        *,
        source: str,
    ) -> dict[str, Any]:
        with self._biz_lock:
            with self._state_lock:
                if self._active_task is not None and not self._serial_allowed_while_busy(
                    spec, args, self._active_task
                ):
                    with i18n.lang_scope(req_lang):
                        return self._busy_error(self._active_task)
            t0 = time.perf_counter()
            try:
                with i18n.lang_scope(req_lang):
                    # 串行动作如需知晓来源（如命令行切换对比对），强制以调用方 source 覆盖 args["_source"]
                    call_args = dict(args)
                    call_args["_source"] = source
                    res = spec.handler(call_args)
                out = self._normalize_result(res)
                if spec.name not in _QUIET_SERIAL_ACTIONS:
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    err_code = ""
                    if not out.get("ok"):
                        err_obj = out.get("error")
                        err_code = str(err_obj.get("code") or "") if isinstance(err_obj, dict) else ""
                    applog.debug(
                        f"action {spec.name} | source={source} | ok={bool(out.get('ok'))}"
                        + (f" | code={err_code}" if err_code else "")
                        + f" | elapsed_ms={elapsed_ms:.1f}"
                    )
                return out
            except Exception as exc:  # noqa: BLE001
                applog.exception(f"serial action failed: {spec.name}", exc)
                return err_envelope(ERR_INTERNAL, str(exc))
            finally:
                self.set_serial_interrupt(None)

    def _start_long_task(
        self,
        spec: _ActionSpec,
        args: dict[str, Any],
        req_lang: str,
        *,
        source: str,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        task_args = dict(args)
        task_args["_source"] = source
        with self._biz_lock:
            with self._state_lock:
                if self._active_task is not None:
                    with i18n.lang_scope(req_lang):
                        return self._busy_error(self._active_task)
            if spec.precheck is not None:
                try:
                    with i18n.lang_scope(req_lang):
                        pre = spec.precheck(task_args)
                except Exception as exc:  # noqa: BLE001
                    applog.exception(f"long task precheck failed: {spec.name}", exc)
                    return err_envelope(ERR_INTERNAL, str(exc))
                if isinstance(pre, dict):
                    if pre.get("error") or pre.get("ok") is False:
                        return self._normalize_result(pre)
                    task_args.update(pre)
            with self._state_lock:
                if self._active_task is not None:
                    with i18n.lang_scope(req_lang):
                        return self._busy_error(self._active_task)
                tid = str(task_id or "").strip() or uuid.uuid4().hex
                task = ActiveTask(
                    task_id=tid,
                    action=spec.name,
                    kind=spec.task_kind,
                    source=str(source or "gui"),
                    state="running",
                    cancel_event=threading.Event(),
                    started_at=time.time(),
                    scope=_resolve_scope(spec.scope_resolver, task_args),
                )
                self._active_task = task

        ctx = TaskContext(self, task)
        applog.debug(
            f"long task started | action={spec.name} | kind={task.kind}"
            f" | source={task.source} | task_id={task.task_id[:8]}"
        )
        self.hub.emit("task-started", task.to_dict())

        def _worker() -> None:
            t_run0 = time.perf_counter()
            result: Any = None
            failed_exc: Exception | None = None
            try:
                with i18n.lang_scope(req_lang):
                    result = spec.handler(ctx, task_args)
            except Exception as exc:  # noqa: BLE001
                failed_exc = exc
                applog.exception(f"long task failed: {spec.name}", exc)
            finally:
                cancelled = task.cancel_event.is_set()
                elapsed_s = time.perf_counter() - t_run0
                applog.debug(
                    f"long task finished | action={spec.name} | kind={task.kind}"
                    f" | task_id={task.task_id[:8]}"
                    f" | status={'failed' if failed_exc is not None else ('cancelled' if cancelled else 'done')}"
                    f" | elapsed_s={elapsed_s:.2f}"
                )
                # 先释放唯一活跃槽位，再广播业务终态与任务结束事件，
                # 彻底杜绝前端/队列收到终态后立即派发下一项撞上 409 BUSY。
                with self._state_lock:
                    if self._pending_ask is not None and self._pending_ask.task_id == task.task_id:
                        self._pending_ask.answer = "cancel"
                        self._pending_ask.event.set()
                        self._pending_ask = None
                    if self._active_task is not None and self._active_task.task_id == task.task_id:
                        self._active_task = None

                for ev_name, ev_payload in ctx._deferred_events:
                    self.hub.emit(ev_name, ev_payload)
                if failed_exc is not None:
                    self.hub.emit(
                        "task-failed",
                        {
                            "task_id": task.task_id,
                            "kind": task.kind,
                            "source": task.source,
                            "message": str(failed_exc),
                        },
                    )
                else:
                    end_event = "task-cancelled" if cancelled else "task-finished"
                    self.hub.emit(
                        end_event,
                        {
                            "task_id": task.task_id,
                            "kind": task.kind,
                            "source": task.source,
                            "result": result,
                        },
                    )
                self.hub.emit("task-idle", {"task_id": task.task_id, "kind": task.kind})

        t = threading.Thread(target=_worker, daemon=True, name=f"wsmc-task-{task.kind}")
        t.start()
        return ok_envelope({"started": True, "task_id": task.task_id, "kind": task.kind})

    def _normalize_result(self, res: Any) -> dict[str, Any]:
        if isinstance(res, dict) and "ok" in res and "api_version" in res:
            return res
        if isinstance(res, dict) and res.get("error") and not res.get("ok"):
            return err_envelope(
                str(res.get("code") or ERR_INVALID_ARGS),
                str(res.get("error")),
                details={k: v for k, v in res.items() if k not in ("error", "code")},
            )
        return ok_envelope(res)

    def _serial_allowed_while_busy(
        self,
        spec: _ActionSpec,
        args: dict[str, Any],
        active: ActiveTask,
    ) -> bool:
        """判断串行动作能否在无交集的长任务期间执行。"""
        if spec.allow_while_busy and active.kind != "settings_migrate":
            return True
        # 设置迁移会改变快照目录和应用数据根，范围无法安全拆分。
        if active.kind == "settings_migrate":
            return False
        if spec.busy_scope_resolver is None:
            return False
        requested = _resolve_scope(spec.busy_scope_resolver, args)
        return not _scopes_overlap(active.scope or (_GLOBAL_SCOPE,), requested)

    def _update_task_progress(self, task_id: str, progress: dict[str, Any]) -> None:
        with self._state_lock:
            if self._active_task is not None and self._active_task.task_id == task_id:
                self._active_task.progress = dict(progress or {})

    def cancel_task(self, task_id: str | None = None) -> dict[str, Any]:
        """直通取消控制：绕过业务锁毫秒级置取消标志。

        当传入 ``task_id`` 时（例如 CLI 流式连接断开），仅在当前活跃任务编号完全匹配时才取消，
        防止连接滞后断开误杀其他客户端刚刚启动的新任务。
        """
        interrupt_fn: Callable[[], None] | None = None
        matched_id: str | None = None
        with self._state_lock:
            task = self._active_task
            if task is not None:
                if task_id is None or task.task_id == str(task_id):
                    task.cancel_event.set()
                    task.state = "cancelling"
                    matched_id = task.task_id
                    if self._pending_ask is not None and self._pending_ask.task_id == task.task_id:
                        self._pending_ask.answer = "cancel"
                        self._pending_ask.event.set()
            elif task_id is None:
                interrupt_fn = self._active_interrupt

        if interrupt_fn is not None:
            try:
                interrupt_fn()
            except Exception:  # noqa: BLE001
                pass
        if matched_id is not None:
            self.hub.emit("task-cancelling", {"task_id": matched_id})
        return ok_envelope({"matched": matched_id is not None, "task_id": matched_id})

    def _ask_user(
        self,
        task_id: str,
        kind: str,
        payload: dict[str, Any],
        *,
        timeout_s: float = DEFAULT_ASK_TIMEOUT_S,
    ) -> str:
        """长任务挂起进入等待确认态，直至答复、取消或超时安全中止。"""
        with self._state_lock:
            task = self._active_task
            if task is None or task.task_id != task_id or task.cancel_event.is_set():
                return "cancel"
            self._ask_seq += 1
            ask = PendingAsk(
                ask_id=self._ask_seq,
                task_id=task_id,
                kind=str(kind),
                payload=dict(payload),
                created_at=time.time(),
                timeout_s=max(0.05, float(timeout_s)),
            )
            self._pending_ask = ask
            task.state = "waiting_ask"

        ask_event_payload = {
            "askId": ask.ask_id,
            "ask_id": ask.ask_id,
            "task_id": task_id,
            "kind": ask.kind,
            **ask.payload,
        }
        self.hub.emit("migrate-dir-ask", ask_event_payload)

        if self.hub.gui_subscriber_count() == 0 and self._on_no_gui_ask is not None:
            try:
                self._on_no_gui_ask(dict(ask_event_payload))
            except Exception as exc:  # noqa: BLE001
                applog.warn(f"on_no_gui_ask hook failed: {exc}")

        deadline = time.monotonic() + ask.timeout_s
        timed_out = False
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                timed_out = True
                break
            if ask.event.wait(min(0.1, rem)):
                break
            with self._state_lock:
                t_cur = self._active_task
                if t_cur is None or t_cur.task_id != task_id or t_cur.cancel_event.is_set():
                    break

        with self._state_lock:
            ans = str(ask.answer or "cancel")
            if timed_out and not ask.event.is_set():
                ans = "cancel"
            if self._pending_ask is ask:
                self._pending_ask = None
            t_cur = self._active_task
            if t_cur is not None and t_cur.task_id == task_id and t_cur.state == "waiting_ask":
                t_cur.state = "cancelling" if t_cur.cancel_event.is_set() else "running"

        if timed_out and not ask.event.is_set():
            self.hub.emit(
                "ask-timeout",
                {"ask_id": ask.ask_id, "task_id": task_id, "kind": ask.kind},
            )
        return ans

    def answer_ask(self, ask_id: int, action: str = "continue") -> dict[str, Any]:
        """直通答复交互式长任务询问；过期、编号不匹配或动作不合法均直接拒绝。"""
        act = str(action or "").strip().lower()
        if act == "abort":
            act = "cancel"
        if act not in ("continue", "cancel", "force"):
            return err_envelope(
                ERR_INVALID_ARGS,
                i18n.t(
                    "无效的回复动作，仅支持 continue / force / cancel。",
                    "Invalid reply action; expected continue, force, or cancel.",
                ),
            )
        with self._state_lock:
            ask = self._pending_ask
            if ask is None or int(ask_id or 0) != ask.ask_id:
                return err_envelope(
                    ERR_ASK_EXPIRED,
                    i18n.t("这次询问已经过期", "This prompt has expired"),
                )
            kind = str(ask.kind or "").strip().lower()
            if kind in ("nowatch", "blocked") and act != "cancel":
                return err_envelope(
                    ERR_INVALID_ARGS,
                    i18n.t(
                        "当前暂停状态仅支持取消中止（cancel）。",
                        "This prompt only accepts 'cancel'.",
                    ),
                )
            if kind in ("locks", "loop") and act == "force":
                return err_envelope(
                    ERR_INVALID_ARGS,
                    i18n.t(
                        "当前阶段不支持强制切换（force），请关闭占用程序后选 continue 或 cancel。",
                        "'force' is not allowed at this stage; use 'continue' or 'cancel'.",
                    ),
                )
            ask.answer = act
            ask.event.set()
        self.hub.emit("ask-answered", {"ask_id": ask.ask_id, "task_id": ask.task_id, "action": act})
        return ok_envelope({"ok": True, "ask_id": ask.ask_id, "action": act})
