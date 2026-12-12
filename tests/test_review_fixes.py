"""代码审查发现的 6 处隐患 TDD 回归测试。

覆盖：
1. [P1] `migrate.delete_link_backup` 与 `migrate.delete_old_target` 必须同步串行完成，
   返回最终结果而非立刻返回 `{"started": True}`。
2. [P1] `InProcBuffer` 在仍有活跃读视图（memoryview）时调用 `close()`，
   不得因 `BufferError` 泄漏底层 `mmap`，应在最后一个视图释放时自动关闭。
3. [P1] `backend/scan_worker.py` 父进程在子进程持续向 `stderr` 输出超过管道容量（>64 KB）
   的警告日志时，不会因管道写满而发生双向死锁。
4. [P1] 双进程模式下 GUI 修改窗口大小不再受 GUI 本地过期的 `store.get_remember_window_size()`
   缓存阻拦，直接交由后端按权威配置决定是否落盘。
5. [P2] 后端目录迁移校验/操作失败返回人类可读的中英文错误文案，而非原始下划线错误码。
6. [P2] `settings.apply` 异步转交目录迁移时若长任务槽已被占用，立刻向前端推送
   `settings-applied` 失败终态，避免前端干等 120 秒超时。
"""

from __future__ import annotations

import json
import os
import pathlib
import queue
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _http_json(
    port: int,
    method: str,
    path: str,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict]:
    from backend.server import get_local_gui_token

    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    src_val = str(req_headers.get("X-Wsmc-Source") or "").strip().lower()
    if src_val != "cli" and "X-Wsmc-Token" not in req_headers:
        tok = get_local_gui_token(port)
        if tok:
            req_headers["X-Wsmc-Token"] = tok
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# 1. [P1] delete_link_backup / delete_old_target 必须同步串行完成并返回最终结果
# ---------------------------------------------------------------------------


def test_delete_backup_and_old_target_run_synchronously(tmp_path, monkeypatch):
    from core import fs_migrate, migrate_links, store
    from backend.service import create_backend_service

    data_dir = tmp_path / "appdata"
    data_dir.mkdir()
    monkeypatch.setattr(store, "_app_base_dir", lambda: str(data_dir))
    monkeypatch.setattr(
        migrate_links, "_registry_path", lambda: str(tmp_path / "links.json")
    )
    store._app_data_root = str(data_dir)
    store._storage_initialized = True
    store._storage_ok = True
    store._storage_state = {"ok": True, "path": str(data_dir)}
    store._data_wiped = False

    backup_dir = tmp_path / "src_backup"
    backup_dir.mkdir()
    (backup_dir / "a.txt").write_text("backup", encoding="utf-8")

    old_target_dir = tmp_path / "old_target"
    old_target_dir.mkdir()
    (old_target_dir / "b.txt").write_text("old", encoding="utf-8")

    link_path = str(tmp_path / "fake_link")
    target_path = str(tmp_path / "cur_target")
    fs_migrate.register_link(link_path, target_path, str(backup_dir), files=1, bytes_=6)
    fs_migrate.set_link_old_target(link_path, str(old_target_dir))

    svc = create_backend_service(
        web_dir=str(REPO_ROOT / "web"),
        cache_static=False,
        runtime_file=str(tmp_path / "rt_sync_del.json"),
    )
    svc.start()
    try:
        # 删除备份：必须等实际删除完成后才返回，不能只返回 {"started": True}
        st, body = _http_json(
            svc.port,
            "POST",
            "/api/cmd/migrate.delete_link_backup",
            {"link": link_path, "permanent": True},
        )
        assert st == 200 and body["ok"] is True
        assert "started" not in body["data"], "删除备份必须同步完成，不能异步立刻返回 started"
        assert not backup_dir.exists(), "接口返回时备份目录必须已经删除完毕"

        # 删除旧迁移目标：必须同步完成并清空登记
        st, body = _http_json(
            svc.port,
            "POST",
            "/api/cmd/migrate.delete_old_target",
            {"link": link_path, "permanent": True},
        )
        assert st == 200 and body["ok"] is True
        assert "started" not in body["data"]
        assert not old_target_dir.exists(), "接口返回时旧迁移目录必须已经删除完毕"
        rec = fs_migrate.get_link_record(link_path) or {}
        assert not rec.get("old_target")
    finally:
        svc.stop()


# ---------------------------------------------------------------------------
# 2. [P1] InProcBuffer 在活跃 memoryview 期间 close() 不泄漏 mmap
# ---------------------------------------------------------------------------


def test_inproc_buffer_closes_mmap_after_last_active_view_released():
    from core.mft.worker import InProcBuffer, open_inproc_buffer_view

    buf = InProcBuffer(4096)
    raw_mmap = buf.buf
    assert raw_mmap is not None and not raw_mmap.closed

    with open_inproc_buffer_view(buf.name) as mv:
        assert len(mv) == 4096
        # 模拟取消时主线程先调 close()，此时工作线程还握着 memoryview
        buf.close()
        # 退出 with 后引用归零，底层 mmap 必须被真正关闭而非因 BufferError 泄漏
    assert raw_mmap.closed, "最后一个读视图释放后底层 mmap 必须被关闭，不能泄漏"


# ---------------------------------------------------------------------------
# 3. [P1] scan_worker 大量 stderr 输出不得与父进程死锁
# ---------------------------------------------------------------------------


def test_scan_worker_heavy_stderr_does_not_deadlock(monkeypatch):
    from backend import scan_worker

    # 构造一个模拟子进程脚本：先向 stderr 狂写 128 KB（远超 Windows 4 KB 管道缓冲），
    # 再向 stdout 写出 done 帧并退出。如果父进程没并发排空 stderr 必死锁卡住。
    helper_code = (
        "import json, sys\n"
        "sys.stdin.readline()\n"
        "sys.stderr.write('W' * (128 * 1024) + '\\n')\n"
        "sys.stderr.flush()\n"
        "sys.stdout.write(json.dumps({'event': 'done', 'snapshot': {'path': 'ok.db'}, 'elapsed_s': 0.1}) + '\\n')\n"
        "sys.stdout.flush()\n"
    )
    monkeypatch.setattr(
        scan_worker, "_worker_command", lambda: [sys.executable, "-c", helper_code]
    )

    res_box: dict = {}

    def _run():
        res_box["res"] = scan_worker.run_isolated_scan(root=str(REPO_ROOT))

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    th.join(timeout=8.0)
    assert not th.is_alive(), "子进程写入 128 KB stderr 时父进程发生管道死锁！"
    assert res_box["res"]["ok"] is True
    assert res_box["res"]["snapshot"]["path"] == "ok.db"


# ---------------------------------------------------------------------------
# 4. [P1] 双进程模式下窗口尺寸保存不被 GUI 本地过期缓存拦住
# ---------------------------------------------------------------------------


def test_window_size_save_delegates_to_external_backend_despite_local_cache(monkeypatch):
    from app.api import Api
    from core import store

    api = Api()
    api.bind_backend(None, port=18888, owns_backend=False)

    # 模拟 GUI 启动时读到旧缓存 remember_window_size=False，随后用户在设置页改成了 True
    monkeypatch.setattr(store, "get_remember_window_size", lambda: False)
    posted: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        api,
        "_post_backend_json",
        lambda path, body=None, **_kw: (posted.append((path, dict(body or {}))) or (200, {"ok": True})),
    )

    api._schedule_window_size_save(1280, 800)
    assert api._pending_window_size == (1280, 800), "双进程模式下不应被本地过期缓存直接拦掉"
    if api._window_size_timer:
        api._window_size_timer.cancel()
    api._flush_window_size_save()
    assert posted == [("/api/cmd/settings.set_window_size", {"width": 1280, "height": 800})]


# ---------------------------------------------------------------------------
# 5. [P2] 后端目录迁移校验失败返回可读中英文提示而非原始英文错误码
# ---------------------------------------------------------------------------


def test_backend_migrate_validation_returns_readable_message(tmp_path, monkeypatch):
    from core import store
    from backend.service import create_backend_service

    data_dir = tmp_path / "appdata"
    data_dir.mkdir()
    monkeypatch.setattr(store, "_app_base_dir", lambda: str(data_dir))
    store._app_data_root = str(data_dir)
    store._storage_initialized = True
    store._storage_ok = True
    store._storage_state = {"ok": True, "path": str(data_dir)}
    store._data_wiped = False

    svc = create_backend_service(
        web_dir=str(REPO_ROOT / "web"),
        cache_static=False,
        runtime_file=str(tmp_path / "rt_mig_msg.json"),
    )
    svc.start()
    try:
        st, body = _http_json(
            svc.port,
            "POST",
            "/api/cmd/migrate.validate",
            {"source": str(tmp_path / "not_exists"), "dest": str(tmp_path / "dst")},
            headers={"X-Wsmc-Lang": "zh"},
        )
        assert st == 200 and body["ok"] is True
        data = body["data"]
        assert data["ok"] is False
        msg = str(data.get("message") or "")
        code = str(data.get("code") or "")
        assert msg and msg != code, f"应返回中文可读提示而非原始错误码: code={code!r} msg={msg!r}"
        assert any("\u4e00" <= ch <= "\u9fff" for ch in msg), f"中文环境下提示应含中文: {msg!r}"
    finally:
        svc.stop()


# ---------------------------------------------------------------------------
# 6. [P2] settings.apply 异步转交目录迁移撞上 BUSY 时必须推失败终态防超时
# ---------------------------------------------------------------------------


def test_settings_apply_migrate_handoff_emits_error_when_busy(tmp_path, monkeypatch):
    from core import store
    from backend.service import create_backend_service

    data_dir = tmp_path / "appdata"
    data_dir.mkdir()
    monkeypatch.setattr(store, "_app_base_dir", lambda: str(data_dir))
    store._app_data_root = str(data_dir)
    store._storage_initialized = True
    store._storage_ok = True
    store._storage_state = {"ok": True, "path": str(data_dir)}
    store._data_wiped = False

    new_snap = tmp_path / "new_snaps"
    new_snap.mkdir()

    svc = create_backend_service(
        web_dir=str(REPO_ROOT / "web"),
        cache_static=False,
        runtime_file=str(tmp_path / "rt_handoff.json"),
    )
    sub = svc.hub.subscribe(client_kind="gui")

    # 模拟转交瞬间长任务槽被占：拦截 settings.apply_migrate 返回 BUSY
    orig_dispatch = svc.scheduler.dispatch

    def _busy_on_migrate(action, *args, **kwargs):
        if action == "settings.apply_migrate":
            return {
                "ok": False,
                "api_version": 1,
                "error": {"code": "BUSY", "message": "busy right now", "details": {}},
            }
        return orig_dispatch(action, *args, **kwargs)

    monkeypatch.setattr(svc.scheduler, "dispatch", _busy_on_migrate)
    svc.start()
    try:
        st, body = _http_json(
            svc.port,
            "POST",
            "/api/cmd/settings.apply",
            {"snapshot_dir": str(new_snap)},
        )
        assert st == 200 and body["ok"] is True
        assert body["data"].get("migrating") is True

        # 必须在极短时间内收到 settings-applied 失败事件，而不是干等超时
        got = None
        deadline = time.time() + 3.0
        while time.time() < deadline:
            try:
                ev = sub.get(timeout=0.1)
            except queue.Empty:
                continue
            if ev and ev.event == "settings-applied":
                got = ev.payload
                break
        assert got is not None, "转交失败时必须立刻推送 settings-applied 终态事件"
        assert got.get("ok") is False
        assert "busy" in str(got.get("error") or "").lower()
    finally:
        sub.close()
        svc.stop()
