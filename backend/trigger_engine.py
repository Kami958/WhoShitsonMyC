"""唯一后端内置自动触发引擎：轻量轮询定时计划与剩余空间阈值规则。

原则：
- 仅在常驻后端内运行，不依赖系统任务计划承载具体业务规则。
- 定时计划（interval / daily / weekly）到点触发，同一分钟内防重复。
- 空间低于阈值（free_below）采用单次边沿触发：跌破后触发 1 次，待剩余空间回到阈值以上再重新武装。
- 后端忙碌时跳过本次触发，不排队、不撞车；触发扫描时固定带 10 秒倒计时提示。
"""

from __future__ import annotations

import datetime
import os
import shutil
import threading
from collections.abc import Callable
from typing import Any

from core import applog, schedule_history, schedules

DEFAULT_COUNTDOWN_SECONDS = 10


def _query_free_bytes_checked(path: str) -> int | None:
    """查询路径所在卷的真实剩余字节数；失败返回 None（委托 ``core.fs_paths.query_free_bytes``）。"""
    from core.fs_paths import query_free_bytes

    return query_free_bytes(path)


class TriggerEngine:
    """后台自动扫描规则轮询评估器。"""

    def __init__(
        self,
        *,
        dispatch_fn: Callable[..., dict[str, Any]],
        is_idle_fn: Callable[[], bool],
        free_bytes_fn: Callable[[str], int | None] = _query_free_bytes_checked,
        poll_interval_s: float = 5.0,
        countdown_s: int = DEFAULT_COUNTDOWN_SECONDS,
    ) -> None:
        self._dispatch = dispatch_fn
        self._is_idle = is_idle_fn
        self._free_bytes = free_bytes_fn
        self._poll_interval_s = max(0.5, float(poll_interval_s))
        self._countdown_s = max(0, int(countdown_s))
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="wsmc-trigger-engine"
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        th = self._thread
        self._thread = None
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=3.0)

    def _loop(self) -> None:
        while not self._stop_evt.wait(self._poll_interval_s):
            try:
                self.evaluate_once()
            except Exception as exc:  # noqa: BLE001
                applog.warn(f"trigger engine tick failed: {exc}")

    def evaluate_once(self, *, now_dt: datetime.datetime | None = None) -> str | None:
        """执行一轮规则评估；若触发了某条规则返回其 id，否则返回 None。"""
        dt = now_dt or datetime.datetime.now()
        now_ts = dt.timestamp()
        minute_key = dt.strftime("%Y-%m-%d %H:%M")

        rules = schedules.list_rules()
        if not rules:
            return None

        # 先刷新全部 free_below 规则的重新武装状态（即便此时后端忙碌，恢复到阈值以上也应记账）
        free_cache: dict[str, int | None] = {}

        def _get_free(root: str) -> int | None:
            key = os.path.normcase(root)
            if key not in free_cache:
                if not os.path.isdir(root):
                    free_cache[key] = None
                else:
                    val = self._free_bytes(root)
                    free_cache[key] = None if val is None or int(val) < 0 else int(val)
            return free_cache[key]

        for r in rules:
            if not r.get("enabled") or r.get("kind") != "free_below":
                continue
            root = str(r.get("root") or "")
            if not root or not os.path.isdir(root):
                continue
            threshold_bytes = int(float(r.get("threshold_gb") or 0) * (1024**3))
            if threshold_bytes <= 0:
                continue
            free_b = _get_free(root)
            if free_b is not None and free_b >= threshold_bytes and not r.get("armed", True):
                schedules.set_rule_armed(str(r["id"]), True)
                r["armed"] = True

        # 后端忙碌时跳过本次触发，不排队、不撞车
        if not self._is_idle():
            return None

        for r in rules:
            if not r.get("enabled"):
                continue
            root = str(r.get("root") or "")
            if not root or not os.path.isdir(root):
                continue
            kind = str(r.get("kind") or "time")
            rid = str(r.get("id") or "")

            should_fire = False
            next_armed: bool | None = None
            trig_key = ""
            fired_free_b: int | None = None
            rule_mode = ""

            if kind == "time":
                mode = str(r.get("mode") or "daily")
                rule_mode = mode
                if mode == "interval":
                    interval_secs = max(300, schedules.resolve_interval_minutes(r) * 60)
                    anchor = float(r.get("last_triggered_at") or r.get("created_at") or 0.0)
                    if anchor > 0 and (now_ts - anchor) >= interval_secs:
                        should_fire = True
                        trig_key = minute_key
                elif mode == "daily":
                    if (
                        dt.hour == int(r.get("hour") or 0)
                        and dt.minute == int(r.get("minute") or 0)
                        and str(r.get("last_trigger_key") or "") != minute_key
                    ):
                        should_fire = True
                        trig_key = minute_key
                elif mode == "weekly":
                    if (
                        dt.weekday() == int(r.get("weekday") or 0)
                        and dt.hour == int(r.get("hour") or 0)
                        and dt.minute == int(r.get("minute") or 0)
                        and str(r.get("last_trigger_key") or "") != minute_key
                    ):
                        should_fire = True
                        trig_key = minute_key
            elif kind == "free_below":
                threshold_bytes = int(float(r.get("threshold_gb") or 0) * (1024**3))
                free_b = _get_free(root)
                if threshold_bytes > 0 and free_b is not None and 0 <= free_b < threshold_bytes and r.get("armed", True):
                    should_fire = True
                    next_armed = False
                    trig_key = minute_key
                    fired_free_b = free_b

            if not should_fire:
                continue

            trig_type = schedule_history.normalize_trigger_type(
                trigger_kind=kind,
                mode=rule_mode,
            )
            trig_detail = schedule_history.format_trigger_detail(
                r,
                trigger_kind=kind,
                free_bytes=fired_free_b,
                threshold_gb=r.get("threshold_gb") if kind == "free_below" else None,
            )
            scan_payload: dict[str, Any] = {
                "root": root,
                "countdown_s": self._countdown_s,
                "trigger_kind": kind,
                "trigger_type": trig_type,
                "trigger_detail": trig_detail,
                "rule_mode": rule_mode,
                "schedule_id": rid,
            }
            if fired_free_b is not None:
                scan_payload["free_bytes"] = int(fired_free_b)
            if kind == "free_below" and r.get("threshold_gb") is not None:
                scan_payload["threshold_gb"] = r.get("threshold_gb")

            res = self._dispatch(
                "scan.start",
                scan_payload,
                source="schedule",
            )
            if isinstance(res, dict) and res.get("ok"):
                schedules.mark_rule_triggered(
                    rid,
                    triggered_at=now_ts,
                    trigger_key=trig_key,
                    armed=next_armed,
                )
                applog.info(f"auto schedule triggered | id={rid} kind={kind} root={root}")
                return rid
        return None
