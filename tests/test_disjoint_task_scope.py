"""长任务范围互斥回归测试。"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace


def _wait_for_active(scheduler, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if scheduler.get_status().get("active_task"):
            return
        time.sleep(0.01)
    raise AssertionError("scoped task did not become active")


def test_scheduler_allows_serial_action_only_for_disjoint_scope():
    """无交集的读取动作放行，包含或相交时仍返回 BUSY。"""
    from backend.events import EventHub
    from backend.protocol import ERR_BUSY, MODE_LONG_TASK, MODE_SERIAL
    from backend.scheduler import BackendScheduler

    hub = EventHub()
    scheduler = BackendScheduler(hub)
    release = threading.Event()

    def long_job(_ctx, _args):
        release.wait(timeout=3.0)
        return {"done": True}

    scheduler.register(
        "scope.long",
        MODE_LONG_TASK,
        long_job,
        scope_resolver=lambda args: [args.get("root")],
    )
    scheduler.register(
        "scope.read",
        MODE_SERIAL,
        lambda args: {"path": args.get("path")},
        busy_scope_resolver=lambda args: [args.get("path")],
    )
    scheduler.register(
        "scope.unknown",
        MODE_SERIAL,
        lambda _args: {"ok": True},
        busy_scope_resolver=lambda _args: None,
    )

    started = scheduler.dispatch("scope.long", {"root": r"C:\Data\A"})
    assert started["ok"] is True
    _wait_for_active(scheduler)

    disjoint = scheduler.dispatch("scope.read", {"path": r"C:\Data\B"})
    assert disjoint["ok"] is True

    child = scheduler.dispatch("scope.read", {"path": r"C:\Data\A\child"})
    assert child["ok"] is False
    assert child["error"]["code"] == ERR_BUSY

    parent = scheduler.dispatch("scope.read", {"path": r"C:\Data"})
    assert parent["ok"] is False
    assert parent["error"]["code"] == ERR_BUSY

    unknown = scheduler.dispatch("scope.unknown", {})
    assert unknown["ok"] is False
    assert unknown["error"]["code"] == ERR_BUSY

    release.set()
    deadline = time.monotonic() + 2.0
    while not scheduler.is_idle() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert scheduler.is_idle() is True


def _write_scope_snapshot(path, root: str, scanned_at: float) -> None:
    from core.models import Entry, SnapshotMeta
    from core.snapshot import write_snapshot

    write_snapshot(
        str(path),
        root,
        [Entry(id=1, parent_id=None, name="", size=0, is_dir=True)],
        SnapshotMeta(
            root=root,
            scanned_at=scanned_at,
            file_count=0,
            dir_count=1,
            total_size=0,
        ),
    )


def test_compare_open_allows_unrelated_task_scope_but_blocks_same_root(tmp_path, monkeypatch):
    """打开另一棵扫描根的快照不会被无关长任务挡住。"""
    from backend.protocol import ERR_BUSY, MODE_LONG_TASK, MODE_SERIAL
    from backend.service import create_backend_service

    root_a = tmp_path / "tree-a"
    root_b = tmp_path / "tree-b"
    root_a.mkdir()
    root_b.mkdir()
    a_old = tmp_path / "a-old.db"
    a_new = tmp_path / "a-new.db"
    b_old = tmp_path / "b-old.db"
    b_new = tmp_path / "b-new.db"
    _write_scope_snapshot(a_old, str(root_a), 1.0)
    _write_scope_snapshot(a_new, str(root_a), 2.0)
    _write_scope_snapshot(b_old, str(root_b), 1.0)
    _write_scope_snapshot(b_new, str(root_b), 2.0)

    def _snapshot_info(path):
        text = str(path)
        return SimpleNamespace(root=str(root_a if "a-" in text else root_b))

    monkeypatch.setattr("backend.service.store.snapshot_info", _snapshot_info)

    svc = create_backend_service(enable_trigger_engine=False)
    release = threading.Event()

    def long_job(_ctx, _args):
        release.wait(timeout=3.0)
        return {"done": True}

    svc.scheduler.register(
        "scope.scan",
        MODE_LONG_TASK,
        long_job,
        scope_resolver=lambda args: [args.get("root")],
    )
    svc.scheduler.register(
        "scope.compare_probe",
        MODE_SERIAL,
        lambda _args: {"opened": True},
        busy_scope_resolver=svc._compare_busy_scope,
    )
    try:
        started = svc.scheduler.dispatch("scope.scan", {"root": str(root_a)})
        assert started["ok"] is True
        _wait_for_active(svc.scheduler)

        unrelated = svc.scheduler.dispatch(
            "scope.compare_probe", {"old_path": str(b_old), "new_path": str(b_new)}
        )
        assert unrelated["ok"] is True, unrelated

        same_root = svc.scheduler.dispatch(
            "scope.compare_probe", {"old_path": str(a_old), "new_path": str(a_new)}
        )
        assert same_root["ok"] is False
        assert same_root["error"]["code"] == ERR_BUSY
    finally:
        release.set()
        deadline = time.monotonic() + 2.0
        while not svc.scheduler.is_idle() and time.monotonic() < deadline:
            time.sleep(0.01)
        svc._close_diff_locked(drop_decompress_cache=True)
