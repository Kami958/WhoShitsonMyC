"""里程碑 1 底层前置补丁与无 GIL 线程池 MFT 解析 TDD 验收测试。

所有测试严格隔离在 pytest 临时目录（tmp_path）内，不触碰本机真实数据目录或磁盘文件。
"""

from __future__ import annotations

import os
import struct
import threading
import time

import pytest

from core import compress, fs_migrate, i18n, snapshots_store, store
from core.models import SnapshotMeta
from core.snapshot import EntryRow, SnapshotWriter


@pytest.fixture(autouse=True)
def _isolate_storage(tmp_path, monkeypatch):
    base = tmp_path / "appdata"
    base.mkdir()
    monkeypatch.setattr(store, "_app_base_dir", lambda: str(base))
    monkeypatch.setattr(store, "_app_base_dir_path", lambda: str(base))
    monkeypatch.setattr(store, "_app_data_root", str(base))
    monkeypatch.setattr(store, "_storage_initialized", True)
    monkeypatch.setattr(store, "_storage_ok", True)
    monkeypatch.setattr(
        store,
        "_storage_state",
        {
            "ok": True,
            "app_data_dir": str(base),
            "path": str(base),
            "reason": "",
            "account": "test",
            "pointer_invalid": False,
        },
    )
    monkeypatch.setattr(store, "_data_wiped", False)
    monkeypatch.setattr(store, "_snapshot_dir", "")
    monkeypatch.setattr(store, "_compress_snapshots", True)
    monkeypatch.setattr(store, "_use_mft", False)
    store.reload_settings_from_disk()
    prev_lang = i18n.get_lang()
    yield
    i18n.set_lang(prev_lang)


def _create_sample_db(path, root: str = "C:\\", payload_size: int = 128) -> SnapshotMeta:
    meta = SnapshotMeta(
        root=root,
        scanned_at=1700000000.0,
        total_size=payload_size,
        file_count=2,
        dir_count=1,
    )
    with SnapshotWriter(str(path), root=root) as w:
        w.add_rows(
            [
                EntryRow(id=1, parent_id=None, name="", is_dir=True, size=payload_size, mtime=0),
                EntryRow(id=2, parent_id=1, name="big.bin", is_dir=False, size=payload_size, mtime=0),
            ]
        )
        w.finalize(meta)
    return meta


# ---- 1. 请求级语言上下文隔离（含后台线程显式传递） ----


def test_i18n_lang_scope_isolates_concurrent_requests_without_mutating_global():
    """lang_scope 必须仅影响当前上下文，不污染全局语言，且并发线程互不串扰。"""
    i18n.set_lang("zh")
    assert i18n.get_lang() == "zh"

    seen: dict[str, list[str]] = {"t1": [], "t2": []}
    barrier = threading.Barrier(2)

    def worker(key: str, lang: str) -> None:
        with i18n.lang_scope(lang):
            barrier.wait(timeout=3.0)
            for _ in range(5):
                seen[key].append(i18n.t("中文", "EN"))
                time.sleep(0.005)

    th1 = threading.Thread(target=worker, args=("t1", "en"))
    th2 = threading.Thread(target=worker, args=("t2", "zh"))
    th1.start()
    th2.start()
    th1.join(timeout=5.0)
    th2.join(timeout=5.0)

    assert seen["t1"] == ["EN"] * 5
    assert seen["t2"] == ["中文"] * 5
    # 全局语言未被改写
    assert i18n.get_lang() == "zh"


def test_i18n_run_in_lang_propagates_to_background_thread():
    """后台线程通过 run_in_lang 执行时，不得退回默认英文。"""
    i18n.set_lang("en")
    out: list[str] = []

    def bg() -> None:
        out.append(i18n.t("简体中文", "English"))

    th = threading.Thread(target=i18n.run_in_lang, args=("zh", bg))
    th.start()
    th.join(timeout=3.0)
    assert out == ["简体中文"]
    assert i18n.get_lang() == "en"


def test_fs_migrate_suffix_scope_isolates_threads(tmp_path):
    """目录迁移备份后缀支持上下文隔离，避免并发切换语言相互污染。"""
    src = str(tmp_path / "appdir")
    fs_migrate.set_backup_suffix(" 原目录备份")
    fs_migrate.set_old_target_suffix(" 旧迁移")

    results: dict[str, tuple[str, str]] = {}

    def _run(key: str, b_suf: str, o_suf: str) -> None:
        with fs_migrate.suffix_scope(backup_suffix=b_suf, old_target_suffix=o_suf):
            time.sleep(0.01)
            results[key] = (
                fs_migrate.unique_backup_path(src),
                fs_migrate.unique_old_target_path(src),
            )

    t1 = threading.Thread(target=_run, args=("en", " original backup", " old migration"))
    t2 = threading.Thread(target=_run, args=("zh", " 原目录备份", " 旧迁移"))
    t1.start()
    t2.start()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)

    assert results["en"][0].endswith(" original backup")
    assert results["en"][1].endswith(" old migration")
    assert results["zh"][0].endswith(" 原目录备份")
    assert results["zh"][1].endswith(" 旧迁移")


# ---- 2. 压缩阶段支持取消检查且清理半成品 ----


def test_compress_db_cancel_aborts_cleanly_and_removes_partial(tmp_path):
    """compress_db 在分块写入期间触发取消必须抛出 CompressCancelled 并清理所有临时文件。"""
    work_dir = tmp_path / "comp_cancel"
    work_dir.mkdir()
    db_path = work_dir / "big.db"
    meta = _create_sample_db(db_path)
    # 追加填充使文件大于单个压缩分块（> 2 MiB），确保中途检查点必被触发
    with open(db_path, "ab") as f:
        f.write(b"0" * (2 * 1024 * 1024 + 4096))

    checks = 0

    def _cancel_after_first() -> bool:
        nonlocal checks
        checks += 1
        return checks >= 2

    with pytest.raises(compress.CompressCancelled):
        compress.compress_db(str(db_path), meta, cancel=_cancel_after_first)

    assert checks >= 2
    assert db_path.is_file()
    leftovers = [p.name for p in work_dir.iterdir() if p.name != db_path.name]
    assert leftovers == [], f"取消压缩后不应残留半成品：{leftovers}"


def test_publish_snapshot_staging_propagates_cancel_without_fallback(tmp_path):
    """publish_snapshot_staging 遇到压缩取消时，必须向上抛出取消异常而不是降级保留未压缩快照。"""
    work_dir = tmp_path / "pub_cancel"
    work_dir.mkdir()
    staging = work_dir / "C_2026-01-01_000000_abcd1234.db.part"
    final_db = work_dir / "C_2026-01-01_000000_abcd1234.db"
    meta = _create_sample_db(staging)

    with pytest.raises(compress.CompressCancelled):
        snapshots_store.publish_snapshot_staging(
            str(staging),
            str(final_db),
            meta,
            compress=True,
            cancel=lambda: True,
        )

    assert not final_db.exists()
    assert not (work_dir / "C_2026-01-01_000000_abcd1234.dbz").exists()


# ---- 3. 全路径写前释放活跃 Diff 句柄 + Windows 路径规范化比对 ----


def test_api_closes_diff_on_note_rename_migrate_and_uninstall_with_normcase(tmp_path):
    """改备注、重命名分组、快照目录迁移、卸载及大小写/斜杠不同路径删改前，必须全部先关闭活跃 Diff。"""
    from app.api import Api

    snap_dir = tmp_path / "appdata" / "snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    snap_a = snap_dir / "C_2026-01-01_000001_aaaa1111.db"
    snap_b = snap_dir / "C_2026-01-01_000002_bbbb2222.db"
    _create_sample_db(snap_a)
    _create_sample_db(snap_b)

    api = Api()
    closed_count = 0

    def _spy_close():
        nonlocal closed_count
        if api._diff is not None or api._diff_key is not None:
            closed_count += 1
        api._diff = None
        api._diff_key = None

    api._close_diff = _spy_close  # type: ignore[method-assign]

    def _arm_diff(p1: str, p2: str) -> None:
        api._diff = object()  # type: ignore[assignment]
        api._diff_key = (p1, p2, "actual")

    # 1) set_snapshot_note 使用不同大小写与正斜杠路径，也必须命中并关闭 Diff
    _arm_diff(str(snap_a), str(snap_b))
    alt_case = str(snap_a).replace("\\", "/").upper()
    res_note = api.set_snapshot_note(alt_case, "hello")
    assert res_note.get("ok") is True
    assert closed_count == 1

    # 2) rename_snapshot_folder 必须关闭活跃 Diff
    store.create_snapshot_folder("grp1")
    _arm_diff(str(snap_a), str(snap_b))
    res_ren = api.rename_snapshot_folder("grp1", "grp2")
    assert res_ren.get("ok") is True
    assert closed_count == 2

    # 3) apply_settings 变更快照目录前必须关闭活跃 Diff
    new_snap_dir = tmp_path / "custom_snaps"
    new_snap_dir.mkdir()
    _arm_diff(str(snap_a), str(snap_b))
    api._run_apply_settings({"snapshot_dir": str(new_snap_dir)})
    assert closed_count == 3

    # 4) uninstall_app_data 清理前必须关闭活跃 Diff
    _arm_diff(str(snap_a), str(snap_b))
    res_un = api.uninstall_app_data(delete_data=False)
    assert res_un.get("ok") is True
    assert closed_count == 4


# ---- 4. 无 GIL 线程池零拷贝 MFT 解析 + 有 GIL 作业对象防孤儿 ----


def _make_mft_file_record(number: int, name: str, *, is_dir: bool = False) -> bytes:
    buf = bytearray(1024)
    buf[0:4] = b"FILE"
    struct.pack_into("<H", buf, 0x14, 0x38)
    flags = 0x0001 | (0x0002 if is_dir else 0)
    struct.pack_into("<H", buf, 0x16, flags)
    struct.pack_into("<I", buf, 0x2C, number)
    off = 0x38
    si_alen = 0x18 + 0x28
    struct.pack_into("<I", buf, off, 0x10)
    struct.pack_into("<I", buf, off + 4, si_alen)
    struct.pack_into("<I", buf, off + 0x10, 0x28)
    struct.pack_into("<H", buf, off + 0x14, 0x18)
    struct.pack_into("<Q", buf, off + 0x18 + 0x10, 132223104000000000)
    off += si_alen

    nb = name.encode("utf-16-le")
    fn_vsize = 0x42 + len(nb)
    fn_alen = ((0x18 + fn_vsize + 7) // 8) * 8
    struct.pack_into("<I", buf, off, 0x30)
    struct.pack_into("<I", buf, off + 4, fn_alen)
    struct.pack_into("<I", buf, off + 0x10, fn_vsize)
    struct.pack_into("<H", buf, off + 0x14, 0x18)
    v = off + 0x18
    struct.pack_into("<Q", buf, v, 5)
    struct.pack_into("<q", buf, v + 0x28, 4096)
    struct.pack_into("<q", buf, v + 0x30, 512)
    struct.pack_into("<I", buf, v + 0x38, 0x10 if is_dir else 0)
    buf[v + 0x40] = len(name)
    buf[v + 0x41] = 1
    buf[v + 0x42 : v + 0x42 + len(nb)] = nb
    off += fn_alen
    struct.pack_into("<I", buf, off, 0xFFFFFFFF)
    return bytes(buf)


def test_mft_thread_pool_parses_inproc_buffer_identically_to_serial():
    """无 GIL 线程池（mmap 零拷贝内存缓冲）必须与串行解析产出完全一致的紧凑表，且关闭后释放映射。"""
    import mmap

    from core.mft import collect, worker

    n = 1200
    blob = bytearray(n * 1024)
    for i in range(n):
        rec = _make_mft_file_record(i, f"文件_{i}.bin", is_dir=(i % 10 == 0))
        blob[i * 1024 : (i + 1) * 1024] = rec

    serial_table = worker._serial_to_compact(memoryview(blob), 1024, bytes_per_sector=0, cluster_size=4096)

    buf_handle = worker.InProcBuffer(len(blob))
    assert isinstance(buf_handle.buf, mmap.mmap)
    buf_handle.buf[: len(blob)] = blob
    pool = worker.ThreadParsePool(workers=4)
    try:
        t_table = collect.collect_compact_from_shared_memory(
            buf_handle,
            len(blob),
            1024,
            workers=4,
            pool=pool,
            bytes_per_sector=0,
            cluster_size=4096,
        )
    finally:
        worker.close_parse_pool(pool)
        buf_handle.close()

    assert buf_handle.buf is None
    assert t_table.n_records == serial_table.n_records == n
    assert t_table.meta == serial_table.meta
    assert len(t_table.names) == len(serial_table.names) == n


def test_begin_parse_pool_always_returns_thread_pool():
    """MFT 解析统一使用进程内零拷贝线程池，不再创建子进程池。"""
    from core.mft import worker

    pool, procs = worker.begin_parse_pool(n_records_hint=100_000, procs=4)
    try:
        assert isinstance(pool, worker.ThreadParsePool)
        assert procs == 4
    finally:
        worker.close_parse_pool(pool)


def test_build_script_requires_free_threaded_python(monkeypatch):
    """构建脚本必须校验 Python 3.14+ 无锁环境，有 GIL 环境直接拒绝打包。"""
    import sys

    import build

    monkeypatch.setattr(sys, "version_info", (3, 12, 13, "final", 0))
    monkeypatch.setattr(sys, "_is_gil_enabled", lambda: True, raising=False)
    with pytest.raises(SystemExit):
        build._ensure_free_threaded_python()

    monkeypatch.setattr(sys, "version_info", (3, 14, 10, "final", 0))
    monkeypatch.setattr(sys, "_is_gil_enabled", lambda: False, raising=False)
    build._ensure_free_threaded_python()


def test_mft_tree_consume_table_and_inplace_rollup_match_standard():
    """建树开启 consume_table、原地上卷与稀疏链接目标后，输出行必须与非消费模式完全一致且释放原始 meta。"""
    from core.mft import pack, tree, worker

    n = 6
    blob = bytearray(n * 1024)
    recs = [
        _make_mft_file_record(0, "$MFT"),
        _make_mft_file_record(1, "unused"),
        _make_mft_file_record(2, "unused2"),
        _make_mft_file_record(3, "unused3"),
        _make_mft_file_record(4, "unused4"),
        _make_mft_file_record(5, ".", is_dir=True),
    ]
    for i, raw in enumerate(recs):
        blob[i * 1024 : (i + 1) * 1024] = raw

    t1 = worker._serial_to_compact(memoryview(blob), 1024)
    t2 = worker._serial_to_compact(memoryview(blob), 1024)
    t1.link_targets = [(5, r"D:\Target")]
    t2.link_targets = [(5, r"D:\Target")]
    assert len(t2.meta) > 0

    rows1, fc1, dc1, sz1, asz1, unr1 = tree.build_entry_rows_from_compact(t1, consume_table=False)
    rows2, fc2, dc2, sz2, asz2, unr2 = tree.build_entry_rows_from_compact(t2, consume_table=True)

    assert t2.meta == b""
    assert t2.link_targets == []
    assert (fc1, dc1, sz1, asz1, unr1) == (fc2, dc2, sz2, asz2, unr2)
    assert [(r.id, r.parent_id, r.name, r.size, r.actual_size, r.link_target) for r in rows1] == [
        (r.id, r.parent_id, r.name, r.size, r.actual_size, r.link_target) for r in rows2
    ]
