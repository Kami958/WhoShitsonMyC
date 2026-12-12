"""全局 SSE 事件总线：支持有界队列防背压、首帧状态同步与 GUI 活跃订阅计数。"""

from __future__ import annotations

import json
import queue
import threading
import time
from dataclasses import dataclass
from typing import Any

# 非终态高频进度事件，队列满时可优先丢弃以保护终态与控制事件
_DROPPABLE_EVENTS = frozenset(
    {
        "scan-progress",
        "migrate-progress",
        "migrate-dir-progress",
        "migrate-dir-restore-progress",
        "delete-progress",
        "link-backup-progress",
        "mft-proc-test-progress",
    }
)


@dataclass(slots=True)
class EventMessage:
    """单条待推送的 SSE 事件消息。"""

    seq: int
    event: str
    payload: dict[str, Any]
    ts: float

    def to_sse_bytes(self) -> bytes:
        body = json.dumps(self.payload, ensure_ascii=False)
        text = f"id: {self.seq}\nevent: {self.event}\ndata: {body}\n\n"
        return text.encode("utf-8")


class EventSubscription:
    """单个客户端的 SSE 订阅句柄。"""

    __slots__ = ("client_kind", "task_filter", "_q", "_closed", "_hub")

    def __init__(
        self,
        hub: "EventHub",
        *,
        client_kind: str = "generic",
        task_filter: str | None = None,
        maxsize: int = 256,
    ) -> None:
        self._hub = hub
        self.client_kind = str(client_kind or "generic").lower()
        self.task_filter = task_filter
        self._q: queue.Queue[EventMessage | None] = queue.Queue(maxsize=max(16, int(maxsize)))
        self._closed = False

    def push(self, msg: EventMessage) -> None:
        if self._closed:
            return
        if self.task_filter is not None:
            tid = msg.payload.get("task_id")
            if tid != self.task_filter:
                return
        try:
            self._q.put_nowait(msg)
            return
        except queue.Full:
            pass
        # 队列已满：若当前事件是高频进度则直接丢弃，否则挤掉最旧一条为关键事件腾位
        if msg.event in _DROPPABLE_EVENTS:
            return
        try:
            self._q.get_nowait()
        except queue.Empty:
            pass
        try:
            self._q.put_nowait(msg)
        except queue.Full:
            pass

    def get(self, timeout: float = 15.0) -> EventMessage | None:
        """阻塞等待下一条事件；超时抛出 ``queue.Empty``，收到 ``None`` 表示订阅关闭。"""
        return self._q.get(timeout=timeout)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._hub._unsubscribe(self)
        try:
            self._q.put_nowait(None)
        except queue.Full:
            try:
                self._q.get_nowait()
            except queue.Empty:
                pass
            try:
                self._q.put_nowait(None)
            except queue.Full:
                pass


class EventHub:
    """进程内线程安全的全局事件广播中心。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seq = 0
        self._subs: set[EventSubscription] = set()

    def subscribe(
        self,
        *,
        client_kind: str = "generic",
        task_filter: str | None = None,
        initial_snapshot: dict[str, Any] | None = None,
    ) -> EventSubscription:
        sub = EventSubscription(self, client_kind=client_kind, task_filter=task_filter)
        with self._lock:
            self._subs.add(sub)
            if initial_snapshot is not None:
                self._seq += 1
                msg = EventMessage(
                    seq=self._seq,
                    event="state-snapshot",
                    payload=dict(initial_snapshot),
                    ts=time.time(),
                )
                sub.push(msg)
        return sub

    def _unsubscribe(self, sub: EventSubscription) -> None:
        with self._lock:
            self._subs.discard(sub)

    def emit(self, event: str, payload: dict[str, Any] | None = None) -> EventMessage:
        with self._lock:
            self._seq += 1
            msg = EventMessage(
                seq=self._seq,
                event=str(event),
                payload=dict(payload or {}),
                ts=time.time(),
            )
            subs = list(self._subs)
        for sub in subs:
            sub.push(msg)
        return msg

    def gui_subscriber_count(self) -> int:
        with self._lock:
            return sum(1 for s in self._subs if s.client_kind == "gui")

    def close_all(self) -> None:
        with self._lock:
            subs = list(self._subs)
        for sub in subs:
            sub.close()
