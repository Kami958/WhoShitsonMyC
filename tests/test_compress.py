"""快照压缩 / 解压测试。"""

from __future__ import annotations

import os
import sys
import tempfile

import pytest

from core.compress import (
    compress_db,
    ensure_db_path,
    is_compressed_path,
    read_meta_any,
    sweep_stale_temp_dbs,
)
from core.differ import Diff
from core.models import Entry, SnapshotMeta
from core.snapshot import write_snapshot
from core.store import (
    delete_snapshot,
    get_compress_snapshots,
    list_snapshots,
    set_compress_snapshots,
)


def _write_sample(db: str, root: str = r"C:\test", when: float = 10.0) -> SnapshotMeta:
    entries = [
        Entry(id=1, parent_id=None, name="", size=150, is_dir=True),
        Entry(id=2, parent_id=1, name="sub", size=100, is_dir=True),
        Entry(id=3, parent_id=2, name="a.txt", size=100, is_dir=False, mtime=42),
        Entry(id=4, parent_id=1, name="b.txt", size=50, is_dir=False),
    ]
    meta = SnapshotMeta(
        root=root,
        scanned_at=when,
        total_size=150,
        file_count=2,
        dir_count=2,
        skipped=["locked"],
    )
    write_snapshot(db, root, entries, meta)
    return meta


def test_compress_and_read_meta_without_full_extract(tmp_path):
    db = os.path.join(tmp_path, "s.db")
    meta = _write_sample(db)
    dbz = compress_db(db, meta)

    assert is_compressed_path(dbz)
    assert dbz.endswith(".dbz")
    assert not os.path.exists(db)  # 源 .db 应被删掉
    assert os.path.isfile(dbz)

    loaded = read_meta_any(dbz)
    assert loaded.root == meta.root
    assert loaded.scanned_at == meta.scanned_at
    assert loaded.total_size == 150
    assert loaded.file_count == 2
    assert loaded.skipped == ["locked"]


def test_ensure_db_path_extracts_on_demand(tmp_path):
    db = os.path.join(tmp_path, "s.db")
    meta = _write_sample(db)
    dbz = compress_db(db, meta)

    out1 = ensure_db_path(dbz)
    assert out1.endswith(".db")
    assert os.path.isfile(out1)
    # 不落应用 cache 目录；二次调用应命中本进程会话登记
    out2 = ensure_db_path(dbz)
    assert out1 == out2
    assert "WhoShitsOnMyC" not in out1.replace("\\", "/").split("/") or "cache" not in out1.lower()

    # 解出的库可读
    from core.snapshot import children_of, open_readonly

    conn = open_readonly(out1)
    try:
        root = list(children_of(conn, None))
        assert len(root) == 1
        kids = {e.name for e in children_of(conn, 1)}
        assert kids == {"sub", "b.txt"}
    finally:
        conn.close()


def test_list_snapshots_includes_dbz(tmp_path):
    plain = os.path.join(tmp_path, "a.db")
    _write_sample(plain, when=10.0)
    db = os.path.join(tmp_path, "b.db")
    meta = _write_sample(db, when=50.0)
    dbz = compress_db(db, meta)

    infos = list_snapshots(str(tmp_path))
    paths = {i.path for i in infos}
    assert plain in paths
    assert dbz in paths
    # 按时间新→旧
    assert infos[0].path == dbz
    assert infos[0].compressed is True
    assert infos[1].compressed is False


def test_diff_via_ensure_db_path(tmp_path):
    old_db = os.path.join(tmp_path, "old.db")
    new_db = os.path.join(tmp_path, "new.db")
    _write_sample(old_db, when=1.0)
    # 新侧：多一个文件
    entries = [
        Entry(id=1, parent_id=None, name="", size=200, is_dir=True),
        Entry(id=2, parent_id=1, name="sub", size=100, is_dir=True),
        Entry(id=3, parent_id=2, name="a.txt", size=100, is_dir=False, mtime=42),
        Entry(id=4, parent_id=1, name="b.txt", size=50, is_dir=False),
        Entry(id=5, parent_id=1, name="c.txt", size=50, is_dir=False),
    ]
    meta_new = SnapshotMeta(
        root=r"C:\test", scanned_at=2.0, total_size=200, file_count=3, dir_count=2
    )
    write_snapshot(new_db, r"C:\test", entries, meta_new)

    old_dbz = compress_db(old_db)
    new_dbz = compress_db(new_db)

    with Diff(ensure_db_path(old_dbz), ensure_db_path(new_dbz)) as diff:
        nodes = {n.name: n for n in diff.compare_children("")}
        assert "c.txt" in nodes
        assert nodes["c.txt"].kind.value == "added"


def test_delete_snapshot_removes_dbz(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "core.snapshots_store.default_snapshot_dir", lambda: str(tmp_path)
    )
    db = os.path.join(tmp_path, "x.db")
    meta = _write_sample(db)
    dbz = compress_db(db, meta)
    assert os.path.exists(dbz)
    delete_snapshot(dbz, permanent=True)
    assert not os.path.exists(dbz)


def test_note_roundtrip_db_and_dbz(tmp_path):
    """备注进文件：.db meta 与 .dbz meta.json 均可读写。"""
    from core.compress import write_snapshot_note
    from core.store import set_note, snapshot_info

    db = os.path.join(tmp_path, "n.db")
    meta = _write_sample(db)
    assert write_snapshot_note(db, "hello") == "hello"
    assert read_meta_any(db).note == "hello"
    assert snapshot_info(db).note == "hello"

    dbz = compress_db(db, read_meta_any(db))
    assert read_meta_any(dbz).note == "hello"
    assert set_note(dbz, "  after zip  ") == "after zip"
    assert snapshot_info(dbz).note == "after zip"
    assert read_meta_any(dbz).note == "after zip"


def test_sweep_stale_temp_dbs(tmp_path, monkeypatch):
    """启动清扫：删遗留 wsmc_*.db；会话在用与无关文件不动。"""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    db = os.path.join(tmp_path, "s.db")
    meta = _write_sample(db)
    dbz = compress_db(db, meta)
    live = ensure_db_path(dbz)  # 登记进本进程会话 → 不能被清扫
    stale = os.path.join(tmp_path, "wsmc_abandoned.db")
    open(stale, "wb").close()
    unrelated = os.path.join(tmp_path, "other.db")
    open(unrelated, "wb").close()

    removed = sweep_stale_temp_dbs()

    assert removed == 1
    assert os.path.isfile(live)
    assert not os.path.exists(stale)
    assert os.path.isfile(unrelated)


@pytest.mark.skipif(sys.platform != "win32", reason="占用跳过依赖 Windows 共享冲突")
def test_sweep_skips_file_held_open(tmp_path, monkeypatch):
    """被其它进程/实例占用的 wsmc_*.db 删除失败 → 视为在用，跳过。"""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    held = os.path.join(tmp_path, "wsmc_inuse.db")
    with open(held, "wb"):
        assert sweep_stale_temp_dbs() == 0
        assert os.path.isfile(held)


def test_compress_setting_roundtrip():
    assert get_compress_snapshots() is False
    assert set_compress_snapshots(True) is True
    assert get_compress_snapshots() is True
    assert set_compress_snapshots(False) is False


def test_actual_size_meta_roundtrip(tmp_path):
    """实际占用的三项在 .db 与 .dbz 两条路径上都要原样往返。

    这三项分别走三套读写代码（写 meta 表、读 meta 表、压缩包里的 json），
    任意一处漏写都会静默变成 0 或丢失。
    """
    from core.compress import read_meta_any
    from core.models import Entry, SnapshotMeta
    from core.snapshot import read_meta, write_snapshot

    db = str(tmp_path / "actual.db")
    meta = SnapshotMeta(
        root="C:\t", scanned_at=1.0, total_size=100,
        file_count=2, dir_count=1,
        actual_size_total=8192, actual_size_recorded=True,
        actual_size_unrecorded=1,
    )
    entries = [
        Entry(id=1, parent_id=None, name="", size=0, is_dir=True, mtime=0),
        Entry(id=2, parent_id=1, name="a.bin", size=100, is_dir=False,
              mtime=0, actual_size=8192),
        Entry(id=3, parent_id=1, name="b.bin", size=0, is_dir=False,
              mtime=0, actual_size=None),
    ]
    write_snapshot(db, "C:\t", entries, meta)

    fresh = read_meta(db)
    assert (
        fresh.actual_size_total, fresh.actual_size_recorded,
        fresh.actual_size_unrecorded,
    ) == (8192, True, 1)

    dbz = compress_db(db)
    packed = read_meta_any(dbz)
    assert (
        packed.actual_size_total, packed.actual_size_recorded,
        packed.actual_size_unrecorded,
    ) == (8192, True, 1)


def test_legacy_deflated_dbz_still_extractable(tmp_path):
    """历史 DEFLATE 压缩的旧版 .dbz 在新版本下仍可无缝读取与解压。"""
    import zipfile

    db = str(tmp_path / "legacy.db")
    meta = _write_sample(db, root=r"C:\legacy")
    legacy_dbz = str(tmp_path / "legacy.dbz")
    from core.compress import _meta_to_json

    with zipfile.ZipFile(legacy_dbz, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.writestr("meta.json", _meta_to_json(meta))
        zf.write(db, arcname="data.db")

    loaded = read_meta_any(legacy_dbz)
    assert loaded.root == r"C:\legacy"
    assert loaded.file_count == 2
    extracted = ensure_db_path(legacy_dbz)
    assert os.path.isfile(extracted) and os.path.getsize(extracted) > 0


def test_read_meta_and_update_note_catch_unsupported_compression(tmp_path, monkeypatch):
    """遇到当前运行库不支持的压缩方法（NotImplementedError）时须转为受控业务异常。"""
    import zipfile
    from core.compress import CompressError, update_dbz_note
    from core.snapshot import SnapshotError

    db = str(tmp_path / "u.db")
    _write_sample(db, root=r"C:\u")
    dbz = compress_db(db)

    def _raise_ni(self, *args, **kwargs):
        raise NotImplementedError("unsupported compression method 99")

    monkeypatch.setattr(zipfile.ZipFile, "read", _raise_ni)
    with pytest.raises(SnapshotError):
        read_meta_any(dbz)
    with pytest.raises(CompressError):
        update_dbz_note(dbz, "new note")

    # data.db 流式解压阶段抛 NotImplementedError 时也须清理临时文件并转为 CompressError
    monkeypatch.undo()
    orig_open = zipfile.ZipFile.open

    def _raise_on_data_read(self, name, mode="r", *args, **kwargs):
        if mode == "r" and getattr(name, "filename", name) == "data.db":
            raise NotImplementedError("unsupported compression method 99")
        return orig_open(self, name, mode, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", _raise_on_data_read)
    with pytest.raises(CompressError):
        update_dbz_note(dbz, "new note 2")
    assert [f for f in os.listdir(tmp_path) if "note-partial" in f] == []

    # 流式解压读取阶段抛出底层压缩流损坏（EOFError / zlib.error）时同样清理临时文件
    def _raise_eof_on_data_read(self, name, mode="r", *args, **kwargs):
        if mode == "r" and getattr(name, "filename", name) == "data.db":
            raise EOFError("truncated stream")
        return orig_open(self, name, mode, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", _raise_eof_on_data_read)
    with pytest.raises(CompressError):
        update_dbz_note(dbz, "new note 3")
    assert [f for f in os.listdir(tmp_path) if "note-partial" in f] == []


def test_update_dbz_note_streams_and_preserves_db_bytes(tmp_path):
    """流式修改 .dbz 备注须保持内部 data.db 字节完全一致且不遗留临时文件。"""
    from core.compress import update_dbz_note

    db = str(tmp_path / "note_stream.db")
    _write_sample(db, root=r"C:\note_stream")
    with open(db, "rb") as fh:
        orig_bytes = fh.read()

    dbz = compress_db(db)
    assert update_dbz_note(dbz, "流式改备注验证") == "流式改备注验证"
    assert read_meta_any(dbz).note == "流式改备注验证"

    extracted = ensure_db_path(dbz)
    with open(extracted, "rb") as fh:
        assert fh.read() == orig_bytes
    # 目标目录下不应残留 .note-partial 临时文件
    leftovers = [f for f in os.listdir(tmp_path) if "note-partial" in f]
    assert leftovers == []
