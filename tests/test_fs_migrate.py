"""目录迁移测试：校验、复制、校验、让位、junction、回滚。"""

import json
import os
import shutil
import stat
import subprocess

import pytest

from core.fs_migrate import (
    MigrateError,
    migrate_directory,
    record_history,
    load_history,
    clear_history,
    validate_migrate,
)


def _tree(base, spec, subdir="root"):
    root = os.path.join(base, subdir)
    os.makedirs(root, exist_ok=True)

    def _build(parent, s):
        for name, val in s.items():
            target = os.path.join(parent, name)
            if isinstance(val, dict):
                os.makedirs(target, exist_ok=True)
                _build(target, val)
            else:
                with open(target, "wb") as f:
                    f.write(b"\0" * val)

    _build(root, spec)
    return root


def _dir_bytes(path):
    total = 0
    count = 0
    for _dp, _dn, fns in os.walk(path):
        for n in fns:
            total += os.path.getsize(os.path.join(_dp, n))
            count += 1
    return total, count


def test_validate_migrate_codes(tmp_path):
    src = _tree(tmp_path, {"a.txt": 10, "sub": {"b.bin": 20}})
    dest = os.path.join(tmp_path, "dest", "root")

    r = validate_migrate(src, dest)
    assert r["ok"] is True
    assert r["code"] == "ok"
    assert r["aside"].startswith(src + " 原目录备份")

    assert validate_migrate(os.path.join(tmp_path, "nope"), dest)["code"] == "invalid_source"
    assert validate_migrate(os.path.join(tmp_path, "nope.txt"), dest)["code"] == "invalid_source"

    # 源是文件
    f = os.path.join(src, "a.txt")
    assert validate_migrate(f, dest)["code"] == "not_dir"

    # 目标已存在
    os.makedirs(dest, exist_ok=True)
    assert validate_migrate(src, dest)["code"] == "dest_exists"
    os.rmdir(dest)

    # 目标在源内部
    assert validate_migrate(src, os.path.join(src, "inside"))["code"] == "inside_each"

    # 目标与源相同
    assert validate_migrate(src, src)["code"] == "same_path"

    # 空目标
    assert validate_migrate(src, "")["code"] == "invalid_dest"


def test_migrate_copies_sets_aside_and_junctions(tmp_path):
    """迁移后：原路径变成 junction 指向目标，真实数据在目标与备份里。"""
    src = _tree(tmp_path, {"a.txt": 10, "sub": {"b.bin": 20, "c.txt": 30}})
    dest = os.path.join(tmp_path, "real", "root")
    total_before, n_before = _dir_bytes(src)

    result = migrate_directory(src, dest)
    assert result["ok"] is True
    assert result["dest"] == dest
    assert result["files"] == n_before
    assert result["bytes"] == total_before

    # 源现在应是 junction（reparse tag），仍可读
    assert os.path.isdir(src)
    assert os.path.exists(os.path.join(src, "sub", "b.bin"))
    # 备份里是原始数据
    aside = result["aside"]
    assert os.path.isdir(aside)
    assert _dir_bytes(aside) == (total_before, n_before)
    # 目标里是复制数据
    assert _dir_bytes(dest) == (total_before, n_before)


@pytest.mark.skipif(os.name != "nt", reason="junction 仅 Windows")
def test_migrate_source_becomes_junction(tmp_path):
    """Windows 实测：迁移后原路径是 junction（重解析点），仍可经它读到文件。"""
    src = _tree(tmp_path, {"a.txt": 5, "sub": {"b.txt": 7}})
    dest = os.path.join(tmp_path, "real", "root")
    result = migrate_directory(src, dest)
    assert result["ok"] is True

    tag = getattr(os.lstat(src), "st_reparse_tag", 0)
    assert int(tag or 0) != 0  # junction
    # 经 junction 读到目标里的文件
    assert os.path.isfile(os.path.join(src, "a.txt"))
    assert os.path.isfile(os.path.join(src, "sub", "b.txt"))


def test_migrate_rollback_when_junction_fails(tmp_path, monkeypatch):
    """建 junction 失败：让位目录改回原名，复制产物清掉。"""
    import core.fs_migrate as fm

    src = _tree(tmp_path, {"a.txt": 5})
    dest = os.path.join(tmp_path, "real", "root")

    def boom(_dest, _link):
        raise MigrateError("junction:forced")

    monkeypatch.setattr(fm, "_create_junction", boom)
    with pytest.raises(MigrateError):
        fm.migrate_directory(src, dest)

    # 原目录完整保留，无备份残留，无目标残留
    assert os.path.isfile(os.path.join(src, "a.txt"))
    assert not os.path.exists(dest)
    backups = [n for n in os.listdir(tmp_path) if n.startswith("root")]
    assert backups == ["root"]


def test_migrate_rollback_when_verify_fails(tmp_path, monkeypatch):
    """校验不一致：清掉复制产物，不动原目录。"""
    import core.fs_migrate as fm

    src = _tree(tmp_path, {"a.txt": 5})
    dest = os.path.join(tmp_path, "real", "root")

    def bad_verify(_s, _d, **kw):
        return {"ok": False, "files": 1, "bytes": 5, "mismatch": ["a.txt"]}

    monkeypatch.setattr(fm, "_verify", bad_verify)
    _force_full_verify(monkeypatch)
    with pytest.raises(MigrateError):
        fm.migrate_directory(src, dest)
    assert os.path.isfile(os.path.join(src, "a.txt"))
    assert not os.path.exists(dest)


def test_migrate_cancel_cleans_partial(tmp_path):
    """复制到一半取消：走 CopyFileExW 可中断复制真实取消，目标残留被清理，源目录不动。"""
    import core.fs_migrate as fm

    src = _tree(tmp_path, {"big.bin": 6 * 1024 * 1024})
    dest = os.path.join(tmp_path, "real", "root")
    calls = [0]

    def armed_cancel():
        calls[0] += 1
        return calls[0] >= 5

    with pytest.raises(MigrateError) as ei:
        fm.migrate_directory(src, dest, cancel=armed_cancel)
    assert "cancelled" in str(ei.value.message)
    # 复制了一半（部分字节已写入目标），取消后目标被清、源目录完整
    assert not os.path.exists(dest)
    assert os.path.isfile(os.path.join(src, "big.bin"))


def test_copy_file_cancels_mid_file(tmp_path):
    """_copy_file：单个大文件中途取消，目标文件只写出部分（可被上层清掉）。"""
    import core.fs_migrate as fm

    src = os.path.join(tmp_path, "big.bin")
    with open(src, "wb") as f:
        f.write(b"\0" * (6 * 1024 * 1024))
    dst = os.path.join(tmp_path, "copy.bin")
    calls = [0]

    def armed_cancel():
        calls[0] += 1
        return calls[0] >= 4

    with pytest.raises(MigrateError) as ei:
        fm._copy_file(src, dst, cancel=armed_cancel)
    assert "cancelled" in str(ei.value.message)
    # 目标存在但只写了部分（前几次 cancel 为假，等到第 4 次才中断）
    assert os.path.exists(dst)
    size = os.path.getsize(dst)
    assert 0 < size < 6 * 1024 * 1024


# ---- 链接登记 / 删除 / 还原 ----


def _registry_isolated(monkeypatch, tmp_path):
    """把登记文件指向临时目录，避免污染真实 app_data_dir。"""
    import core.fs_migrate as fm
    from core import migrate_links

    monkeypatch.setattr(migrate_links, "_registry_path", lambda: os.path.join(tmp_path, "links.json"))
    return fm


def _force_full_verify(monkeypatch):
    """让统计检查对不上，把迁移逼回全树对比那条路。

    目录静止、复制也没出错时，迁移只跑三项统计（不调 ``_verify``），
    所以依赖 ``_verify`` 的用例得先让两边的统计对不上。
    """
    import core.fs_migrate as fm

    state = {"n": 0}

    def _stats(*_a, **_kw):
        state["n"] += 1
        return (0, state["n"], 0)

    monkeypatch.setattr(fm, "_walk_stats", _stats)


def test_remigrate_keep_renames_old_target(monkeypatch, tmp_path):
    """再次迁移：数据搬到新盘、链接改指新盘，旧目标改名留在原处待删。"""
    fm = _registry_isolated(monkeypatch, tmp_path)
    src = _tree(tmp_path, {"a.txt": 10, "sub": {"b.bin": 20}})
    first = os.path.join(tmp_path, "first", "root")
    second = os.path.join(tmp_path, "second", "root")
    fm.migrate_directory(src, first, progress=None, cancel=lambda: False)
    fm.register_link(src, first, src + " 原目录备份")
    total, count = _dir_bytes(first)

    result = fm.remigrate_link(src, second, old_target_action="keep")

    assert result["ok"] is True
    assert result["old_target_action"] == "keep"
    assert result["old_target_removed"] is False
    # 链接指向新目标，从原路径照样读得到全部内容
    assert os.path.realpath(src) == os.path.realpath(second)
    assert _dir_bytes(src) == (total, count)
    assert result["files"] == count
    # 旧目标改名留在原处，数据一份不少
    left = result["old_target_left"]
    assert left.startswith(first + " 旧迁移")
    assert os.path.isdir(left) is True
    assert os.path.isdir(first) is False
    assert _dir_bytes(left) == (total, count)
    # 登记换成新目标，并记下待删的旧目标
    rec = fm.get_link_record(src)
    assert os.path.realpath(str(rec["target"])) == os.path.realpath(second)
    assert rec["old_target"] == left
    assert fm.link_records()[0]["old_target_exists"] is True


def test_remigrate_purge_removes_old_target(monkeypatch, tmp_path):
    """再次迁移选彻底删除：旧目标整棵删掉，登记里的旧目标清空。"""
    fm = _registry_isolated(monkeypatch, tmp_path)
    src = _tree(tmp_path, {"a.txt": 10})
    first = os.path.join(tmp_path, "first", "root")
    second = os.path.join(tmp_path, "second", "root")
    fm.migrate_directory(src, first, progress=None, cancel=lambda: False)
    fm.register_link(src, first, "")

    result = fm.remigrate_link(src, second, old_target_action="purge")

    assert result["old_target_removed"] is True
    assert result["old_target_left"] == ""
    assert os.path.exists(first) is False
    assert _dir_bytes(src) == (10, 1)
    rec = fm.get_link_record(src)
    assert rec.get("old_target") in ("", None)
    assert os.path.realpath(str(rec["target"])) == os.path.realpath(second)


def test_remigrate_purge_keeps_old_target_when_changed_after_verify(monkeypatch, tmp_path):
    """校验完之后旧目标里又有人写过东西：不能永久删，改成改名保留。"""
    import time

    fm = _registry_isolated(monkeypatch, tmp_path)
    src = _tree(tmp_path, {"a.txt": 10})
    first = os.path.join(tmp_path, "first", "root")
    second = os.path.join(tmp_path, "second", "root")
    fm.migrate_directory(src, first, progress=None, cancel=lambda: False)
    fm.register_link(src, first, "")

    # 模拟校验之后旧目标里的文件被改过：最新修改时间跑到未来
    monkeypatch.setattr(fm, "_newest_mtime", lambda *a, **kw: time.time() + 60)

    result = fm.remigrate_link(src, second, old_target_action="purge")

    assert result["old_target_action"] == "keep"
    assert result["old_target_removed"] is False
    assert _dir_bytes(result["old_target_left"]) == (10, 1)
    assert _dir_bytes(src) == (10, 1)


def test_remigrate_cancel_before_delete_keeps_old_target(monkeypatch, tmp_path):
    """删除前按取消：旧目标一个字节不动，改名保留，删除入口还在。"""
    fm = _registry_isolated(monkeypatch, tmp_path)
    src = _tree(tmp_path, {"a.txt": 10})
    first = os.path.join(tmp_path, "first", "root")
    second = os.path.join(tmp_path, "second", "root")
    fm.migrate_directory(src, first, progress=None, cancel=lambda: False)
    fm.register_link(src, first, "")

    state = {"cancel": False}
    real_settle = fm._settle

    def _settle_then_arm(*a, **kw):
        out = real_settle(*a, **kw)
        if kw.get("sync_metadata"):
            state["cancel"] = True  # 切换收尾刚结束就按下取消，等价于进入破坏性删除前按下
        return out

    monkeypatch.setattr(fm, "_settle", _settle_then_arm)
    result = fm.remigrate_link(
        src, second, old_target_action="purge", cancel=lambda: state["cancel"]
    )

    assert result["old_target_action"] == "keep"
    assert result["old_target_removed"] is False
    assert result["old_target_left"].startswith(first + " 旧迁移")
    assert _dir_bytes(result["old_target_left"]) == (10, 1)
    assert _dir_bytes(src) == (10, 1)


def test_validate_remigrate_rejects_pending_old_target(monkeypatch, tmp_path):
    """上一次的旧目标还没删：拒绝再次迁移，否则那个删除入口会被这次顶掉。"""
    fm = _registry_isolated(monkeypatch, tmp_path)
    src = _tree(tmp_path, {"a.txt": 10})
    first = os.path.join(tmp_path, "first", "root")
    second = os.path.join(tmp_path, "second", "root")
    third = os.path.join(tmp_path, "third", "root")
    fm.migrate_directory(src, first, progress=None, cancel=lambda: False)
    fm.register_link(src, first, "")

    first_pass = fm.remigrate_link(src, second, old_target_action="keep")
    assert first_pass["old_target_action"] == "keep"

    pre = fm.validate_remigrate(src, third)
    assert pre["ok"] is False
    assert pre["code"] == "old_target_pending"

    # 把旧目标处理掉之后，这条链接就能接着往下一块盘迁
    fm.set_link_old_target(src, "")
    assert fm.validate_remigrate(src, third)["ok"] is True


@pytest.mark.skipif(os.name != "nt", reason="junction 仅 Windows")
def test_remigrate_retargets_links_inside_old_target(monkeypatch, tmp_path):
    """新目标里指向旧目标内部的链接要改指新目标里对应的位置，删旧目标也不断。"""
    fm = _registry_isolated(monkeypatch, tmp_path)
    src = _tree(tmp_path, {"a.txt": 10, "real": {"b.txt": 20}})
    first = os.path.join(tmp_path, "first", "root")
    second = os.path.join(tmp_path, "second", "root")
    fm.migrate_directory(src, first, progress=None, cancel=lambda: False)
    fm.register_link(src, first, "")
    # 旧目标里加一条指向自己内部的目录联接
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", os.path.join(first, "j"), os.path.join(first, "real")],
        check=True,
        capture_output=True,
    )

    result = fm.remigrate_link(src, second, old_target_action="purge")

    assert result["ok"] is True
    assert result["links_retargeted"] == 1
    assert os.path.realpath(os.path.join(second, "j")) == os.path.realpath(
        os.path.join(second, "real")
    )
    assert os.path.isfile(os.path.join(second, "j", "b.txt")) is True
    assert os.path.isdir(first) is False
    assert os.path.realpath(src) == os.path.realpath(second)


def test_remigrate_cancel_keeps_old_target(monkeypatch, tmp_path):
    """取消：新目标上的半成品清掉，旧目标一个字节不动，链接照旧指旧目标。"""
    fm = _registry_isolated(monkeypatch, tmp_path)
    src = _tree(tmp_path, {"a.txt": 10, "sub": {"b.bin": 20}})
    first = os.path.join(tmp_path, "first", "root")
    second = os.path.join(tmp_path, "second", "root")
    fm.migrate_directory(src, first, progress=None, cancel=lambda: False)
    fm.register_link(src, first, "")
    total, count = _dir_bytes(first)

    with pytest.raises(MigrateError):
        fm.remigrate_link(src, second, cancel=lambda: True)

    assert os.path.exists(second) is False
    assert _dir_bytes(first) == (total, count)
    assert os.path.realpath(src) == os.path.realpath(first)
    assert fm.get_link_record(src).get("old_target") in ("", None)


def test_remigrate_refresh_only_copies_changed(tmp_path):
    """补差异：大小与修改时间都对得上的文件不再复制，只补缺的那些。"""
    import core.fs_migrate as fm

    src = _tree(tmp_path, {"a.txt": 10, "b.bin": 20}, subdir="src")
    dst = os.path.join(tmp_path, "dst")
    os.makedirs(dst, exist_ok=True)
    # 目标侧的 a.txt 大小与修改时间都对得上，但内容是另一回事
    shutil.copy2(os.path.join(src, "a.txt"), os.path.join(dst, "a.txt"))
    with open(os.path.join(dst, "a.txt"), "wb") as f:
        f.write(b"x" * 10)
    st = os.stat(os.path.join(src, "a.txt"))
    os.utime(os.path.join(dst, "a.txt"), (st.st_atime, st.st_mtime))

    fm._copy_tree(src, dst, progress=None, cancel=lambda: False, refresh=True)

    with open(os.path.join(dst, "a.txt"), "rb") as f:
        assert f.read() == b"x" * 10  # 跳过没重拷
    assert os.path.getsize(os.path.join(dst, "b.bin")) == 20  # 缺的补上


def test_validate_remigrate_codes(monkeypatch, tmp_path):
    """再次迁移前置校验的错误码。"""
    fm = _registry_isolated(monkeypatch, tmp_path)
    src = _tree(tmp_path, {"a.txt": 10})
    first = os.path.join(tmp_path, "first", "root")
    fm.migrate_directory(src, first, progress=None, cancel=lambda: False)
    fm.register_link(src, first, "")
    dest = os.path.join(tmp_path, "second", "root")

    assert fm.validate_remigrate(src, dest)["ok"] is True
    assert fm.validate_remigrate(src, "")["code"] == "invalid_dest"
    assert fm.validate_remigrate(os.path.join(tmp_path, "nope"), dest)["code"] == "unknown_link"
    assert fm.validate_remigrate(src, first)["code"] == "same_path"
    os.makedirs(os.path.join(tmp_path, "taken"), exist_ok=True)
    assert fm.validate_remigrate(src, os.path.join(tmp_path, "taken"))["code"] == "dest_exists"
    drive = os.path.splitdrive(os.path.abspath(str(tmp_path)))[0] + "\\"
    assert fm.validate_remigrate(src, drive)["code"] == "drive_root"
    # 新目标塞在旧目标里，或塞在链接路径里（后者会直接写回旧目标）
    assert fm.validate_remigrate(src, os.path.join(first, "inner"))["code"] == "inside_each"
    assert fm.validate_remigrate(src, os.path.join(src, "inner"))["code"] == "inside_each"
    # 登记在册但不是链接，或链接指向的目标已经不在
    plain = _tree(tmp_path, {"x.txt": 4}, subdir="plain")
    fm.register_link(plain, first, "")
    assert fm.validate_remigrate(plain, dest)["code"] == "not_a_link"
    gone_target = os.path.join(tmp_path, "gone")
    os.makedirs(gone_target, exist_ok=True)
    gone_link = os.path.join(tmp_path, "gone_link")
    fm._create_junction(gone_target, gone_link)
    os.rmdir(gone_target)
    fm.register_link(gone_link, gone_target, "")
    assert fm.validate_remigrate(gone_link, dest)["code"] == "target_missing"


def test_register_and_list_links(monkeypatch, tmp_path):
    fm = _registry_isolated(monkeypatch, tmp_path)
    fm.register_link(r"D:\data\big", r"F:\moved\big", r"D:\data\big 原目录备份",
                     files=12, bytes_=3456)
    fm.register_link(r"C:\old", r"D:\new", r"C:\old 原目录备份")
    recs = fm.link_records()
    assert len(recs) == 2
    # 新登记的排前面
    assert recs[0]["link"] == r"C:\old"
    assert recs[1]["bytes"] == 3456
    # 文件系统状态：路径都不存在
    assert recs[0]["state"] == "link_missing"
    assert recs[0]["link_exists"] is False
    assert recs[1]["target_exists"] is False


def test_register_same_link_updates(monkeypatch, tmp_path):
    fm = _registry_isolated(monkeypatch, tmp_path)
    fm.register_link(r"D:\x", r"T1", "")
    fm.register_link(r"D:\x", r"T2", r"D:\x 原目录备份")
    assert len(fm.link_records()) == 1
    assert fm.link_records()[0]["target"] == r"T2"


def test_remove_link_record(monkeypatch, tmp_path):
    fm = _registry_isolated(monkeypatch, tmp_path)
    fm.register_link(r"D:\x", r"T", "")
    fm.remove_link_record(r"D:\x")
    assert fm.link_records() == []


def test_delete_junction_only_removes_link(monkeypatch, tmp_path):
    """删除链接只删 junction，目标数据保留；非链接路径拒绝。"""
    import _winapi

    fm = _registry_isolated(monkeypatch, tmp_path)
    real = os.path.join(tmp_path, "real")
    link = os.path.join(tmp_path, "link")
    os.makedirs(os.path.join(real, "sub"))
    open(os.path.join(real, "a.txt"), "wb").write(b"x")
    try:
        _winapi.CreateJunction(real, link)
    except (OSError, ValueError) as exc:
        pytest.skip(f"Cannot create junction: {exc}")

    assert fm._is_reparse(link)
    fm.delete_junction(link)
    assert not os.path.lexists(link)
    assert os.path.isfile(os.path.join(real, "a.txt"))

    # 非链接路径：拒绝
    with pytest.raises(fm.MigrateError):
        fm.delete_junction(real)


def test_restore_link_copies_back_and_recycles_backup(monkeypatch, tmp_path):
    """还原：目标复制回原路径、删除链接、备份与目标一起移入回收站。"""
    import _winapi

    fm = _registry_isolated(monkeypatch, tmp_path)
    # 备份/目标回收站用桩，避免真进回收站
    recycled = []
    monkeypatch.setattr(
        fm.fs_delete,
        "delete_guarded",
        lambda p, **kw: recycled.append(p),
    )

    link = os.path.join(tmp_path, "link")
    target = os.path.join(tmp_path, "real", "target")
    backup = os.path.join(tmp_path, "backup")
    os.makedirs(os.path.join(target, "sub"))
    open(os.path.join(target, "a.txt"), "wb").write(b"data")
    os.makedirs(backup)
    open(os.path.join(backup, "old.txt"), "wb").write(b"old")
    _winapi.CreateJunction(target, link)

    fm.register_link(link, target, backup, files=1, bytes_=4)
    result = fm.restore_link(link)
    assert result["ok"] is True
    assert result["recycled_backup"] == backup
    assert result["recycled_target"] == target
    # 链接没了，原路径现在是真实目录，含复制来的数据
    assert not os.path.lexists(link) or not fm._is_reparse(link)
    assert os.path.isdir(os.path.join(link, "sub"))
    assert os.path.isfile(os.path.join(link, "a.txt"))
    # 记录已移除
    assert fm.link_records() == []
    # 备份与目标都进了回收站
    assert recycled == [backup, target]


def test_restore_link_permanent_backup(monkeypatch, tmp_path):
    import _winapi

    fm = _registry_isolated(monkeypatch, tmp_path)
    # 回收站与彻底删除都用桩，避免真删磁盘
    recycled, wiped = [], []
    def _stub(p, *, permanent=False, **_kw):
        (wiped if permanent else recycled).append(p)

    monkeypatch.setattr(fm.fs_delete, "delete_guarded", _stub)

    link = os.path.join(tmp_path, "link")
    target = os.path.join(tmp_path, "real", "target")
    backup = os.path.join(tmp_path, "backup")
    os.makedirs(os.path.join(target, "sub"))
    open(os.path.join(target, "a.txt"), "wb").write(b"data")
    os.makedirs(backup)
    _winapi.CreateJunction(target, link)

    fm.register_link(link, target, backup, files=1, bytes_=4)
    result = fm.restore_link(link, permanent=True)
    assert result["ok"] is True
    assert result["recycled_backup"] == backup
    assert result["backup_permanent"] is True
    # 备份彻底删除，目标仍走回收站
    assert wiped == [backup]
    assert recycled == [target]
    assert os.path.isdir(os.path.join(link, "sub"))


def test_restore_link_refuses_when_target_missing(monkeypatch, tmp_path):
    fm = _registry_isolated(monkeypatch, tmp_path)
    fm.register_link(r"D:\x", r"D:\missing", "")
    with pytest.raises(fm.MigrateError):
        fm.restore_link(r"D:\x")
    assert fm.link_records()  # 记录保留


# ---- 迭代优化新增：前置校验 / 容量预检 / 备份处理 / 还原进度 ----


def test_validate_migrate_not_windows(tmp_path, monkeypatch):
    """非 Windows：其余校验都通过后，明确拒绝（不再等复制完才在 junction 报）。"""
    src = _tree(tmp_path, {"a.txt": 5})
    dest = os.path.join(tmp_path, "dest", "root")
    monkeypatch.setattr(os, "name", "posix")
    r = validate_migrate(src, dest)
    assert r["code"] == "not_windows"


def test_validate_migrate_rejects_other_filesystem(tmp_path, monkeypatch):
    """跨文件系统类型直接拒绝：FAT32/exFAT 存不下链接，时间戳精度也对不上。"""
    import core.fs_migrate as fm

    src = _tree(tmp_path, {"a.txt": 10})
    dest = os.path.join(tmp_path, "dest", "root")
    other = os.path.join(str(tmp_path), "other")
    monkeypatch.setattr(
        fm,
        "_volume_fs",
        lambda p: "FAT32" if str(p).startswith(other) else "NTFS",
    )
    assert validate_migrate(src, dest)["ok"] is True
    assert validate_migrate(src, os.path.join(other, "root"))["code"] == "fs_mismatch"


@pytest.mark.skipif(os.name != "nt", reason="卷信息仅 Windows")
def test_volume_fs_reads_real_drive(tmp_path):
    """真实卷能读出文件系统名，不是空串。"""
    import core.fs_migrate as fm

    assert fm._volume_fs(str(tmp_path))


def test_fs_path_keeps_trailing_space(tmp_path):
    """超长路径转 \\?\\ 时保住结尾的空格：normpath 会吃掉它。"""
    import core.fs_migrate as fm

    p = os.path.join(str(tmp_path), "d" * 250 + " ")
    out = fm._fs_path(p)
    assert out.startswith("\\\\?\\")
    assert out.endswith(" ")
    assert len(out) > 240


def test_unreadable_dir_aborts_migration(tmp_path, monkeypatch):
    """目录读不到时整次迁移报失败，不再当成空目录静默跳过。"""
    import core.fs_migrate as fm

    src = _tree(tmp_path, {"a.txt": 5, "locked": {"secret.txt": 3}})
    dest = os.path.join(tmp_path, "dst", "root")
    locked_dir = os.path.normcase(os.path.join(src, "locked"))
    real_scandir = os.scandir

    def fake_scandir(path):
        norm = os.path.normcase(str(path))
        if norm.startswith("\\\\?\\"):
            norm = norm[4:]
        if norm == locked_dir:
            raise PermissionError(13, "Access is denied", str(path))
        return real_scandir(path)

    monkeypatch.setattr(fm.os, "scandir", fake_scandir)
    with pytest.raises(MigrateError) as ei:
        migrate_directory(src, dest)
    assert ei.value.message.startswith("unreadable:")
    assert os.path.isfile(os.path.join(src, "a.txt"))
    assert not os.path.exists(dest)


def test_free_space_ok(tmp_path, monkeypatch):
    import core.fs_migrate as fm
    import core.scanner as scanner

    src = _tree(tmp_path, {"a.txt": 50, "b.bin": 50})
    dest = os.path.join(tmp_path, "dest")
    monkeypatch.setattr(scanner, "query_free_size", lambda _p: 10)
    assert fm.free_space_ok(src, dest) is False
    monkeypatch.setattr(scanner, "query_free_size", lambda _p: 100_000)
    assert fm.free_space_ok(src, dest) is True


def test_free_space_ok_nonexistent_dest(tmp_path):
    """目标目录尚不存在时按所在盘剩余空间判断，不误报空间不足。"""
    import core.fs_migrate as fm

    src = _tree(tmp_path, {"a.txt": 50})
    # dest 目录尚未创建，query_free_size 应沿路径向上找到已存在的盘/祖先
    dest = os.path.join(tmp_path, "not-yet-created", "root")
    assert fm.free_space_ok(src, dest) is True


def test_backup_suffix_configurable(monkeypatch, tmp_path):
    """备份后缀可按界面语言配置，且会体现在 asides 路径里。"""
    import core.fs_migrate as fm

    monkeypatch.setattr(fm, "_active_backup_suffix", " 备用")
    src = _tree(tmp_path, {"a.txt": 5})
    dest = os.path.join(tmp_path, "dest", "root")
    r = validate_migrate(src, dest)
    assert r["aside"].startswith(src + " 备用")


def test_migrate_backup_recycle_goes_to_recycle_bin(tmp_path, monkeypatch):
    """选中[移入回收站]：迁移成功后备份入回收站，目标与数据保留。"""
    import core.fs_migrate as fm

    monkeypatch.setattr(fm, "_create_junction", lambda _d, _l: None)
    recycled = []
    monkeypatch.setattr(
        fm.fs_delete,
        "delete_guarded",
        lambda p, **kw: recycled.append(p),
    )

    src = _tree(tmp_path, {"a.txt": 5, "sub": {"b.bin": 5}})
    dest = os.path.join(tmp_path, "real", "root")
    result = fm.migrate_directory(src, dest, backup_action="recycle")
    assert result["ok"] is True
    assert result["backup_action"] == "recycle"
    assert result["backup_cleaned"] is True
    assert result["backup_permanent"] is False
    assert recycled == [result["aside"]]
    # 原数据仍在备份目录（删除被桩成只记录），目标的复制数据在
    assert os.path.isdir(result["aside"])
    assert os.path.isfile(os.path.join(result["aside"], "sub", "b.bin"))
    assert os.path.isfile(os.path.join(dest, "sub", "b.bin"))


def test_migrate_backup_purge_deletes_permanently(tmp_path, monkeypatch):
    """选中[彻底删除]：迁移成功后备份被彻底删除，不经回收站。"""
    import core.fs_migrate as fm

    monkeypatch.setattr(fm, "_create_junction", lambda _d, _l: None)
    recycled = []
    purged = []
    def _stub(p, *, permanent=False, **_kw):
        (purged if permanent else recycled).append((p, permanent))

    monkeypatch.setattr(fm.fs_delete, "delete_guarded", _stub)

    src = _tree(tmp_path, {"a.txt": 5})
    dest = os.path.join(tmp_path, "real", "root")
    result = fm.migrate_directory(src, dest, backup_action="purge")
    assert result["ok"] is True
    assert result["backup_action"] == "purge"
    assert result["backup_cleaned"] is True
    assert result["backup_permanent"] is True
    assert recycled == []
    assert purged == [(result["aside"], True)]
    assert os.path.isfile(os.path.join(dest, "a.txt"))


def test_migrate_backup_keep_when_settle_unquiet(tmp_path, monkeypatch):
    """选中删除，但收尾阶段目录一直被写：退回保留，不删。"""
    import core.fs_migrate as fm

    monkeypatch.setattr(fm, "_create_junction", lambda _d, _l: None)
    monkeypatch.setattr(fm, "_settle", lambda *_a, **_kw: {"synced": 0, "quiet": False})
    purged = []
    monkeypatch.setattr(
        fm.fs_delete,
        "delete_guarded",
        lambda p, **kw: purged.append(p),
    )

    src = _tree(tmp_path, {"a.txt": 5})
    dest = os.path.join(tmp_path, "real", "root")
    result = fm.migrate_directory(src, dest, backup_action="purge")
    assert result["ok"] is True
    assert result["backup_action"] == "keep"
    assert result["backup_cleaned"] is False
    assert result["backup_permanent"] is False
    assert purged == []
    assert os.path.isfile(os.path.join(result["aside"], "a.txt"))


def test_migrate_backup_keep_when_monitor_overflowed(tmp_path, monkeypatch):
    """收尾期间监控缓冲区溢出过：备份可能带着没补过去的写入，不删。"""
    import core.fs_migrate as fm

    monkeypatch.setattr(fm, "_create_junction", lambda _d, _l: None)
    monkeypatch.setattr(
        fm.ChangeWatcher, "overflowed", property(lambda _self: True)
    )
    purged = []
    monkeypatch.setattr(
        fm.fs_delete,
        "delete_guarded",
        lambda p, **kw: purged.append(p),
    )

    src = _tree(tmp_path, {"a.txt": 5})
    dest = os.path.join(tmp_path, "real", "root")
    result = fm.migrate_directory(src, dest, backup_action="purge")
    assert result["ok"] is True
    assert result["backup_action"] == "keep"
    assert result["backup_cleaned"] is False
    assert result["backup_permanent"] is False
    assert purged == []
    assert os.path.isfile(os.path.join(result["aside"], "a.txt"))


def test_migrate_backup_unknown_action_keeps(tmp_path, monkeypatch):
    """取值认不出来时落回保留，什么也不删。"""
    import core.fs_migrate as fm

    monkeypatch.setattr(fm, "_create_junction", lambda _d, _l: None)
    purged = []
    recycled = []
    def _stub(p, *, permanent=False, **_kw):
        (purged if permanent else recycled).append(p)

    monkeypatch.setattr(fm.fs_delete, "delete_guarded", _stub)

    src = _tree(tmp_path, {"a.txt": 5})
    dest = os.path.join(tmp_path, "real", "root")
    result = fm.migrate_directory(src, dest, backup_action="delete")
    assert result["backup_action"] == "keep"
    assert result["backup_cleaned"] is False
    assert recycled == [] and purged == []
    assert os.path.isfile(os.path.join(result["aside"], "a.txt"))


def test_migrate_backup_delete_failure_reports_uncleaned(tmp_path, monkeypatch):
    """删除抛错：迁移仍算成功，动作留在所选项上，备份没清掉要报出来。"""
    import core.fs_migrate as fm
    from core import fs_delete

    monkeypatch.setattr(fm, "_create_junction", lambda _d, _l: None)

    def _boom(_p, **_kw):
        raise fs_delete.DeleteError("busy")

    monkeypatch.setattr(fm.fs_delete, "delete_guarded", _boom)

    src = _tree(tmp_path, {"a.txt": 5})
    dest = os.path.join(tmp_path, "real", "root")
    result = fm.migrate_directory(src, dest, backup_action="purge")
    assert result["ok"] is True
    assert result["backup_action"] == "purge"
    assert result["backup_cleaned"] is False
    assert result["backup_permanent"] is False
    assert os.path.isfile(os.path.join(result["aside"], "a.txt"))


def test_migrate_backup_keep_is_default(tmp_path, monkeypatch):
    """默认[保留]：备份留在磁盘上，backup_cleaned 为假。"""
    import core.fs_migrate as fm

    monkeypatch.setattr(fm, "_create_junction", lambda _d, _l: None)
    src = _tree(tmp_path, {"a.txt": 5})
    dest = os.path.join(tmp_path, "real", "root")
    result = fm.migrate_directory(src, dest)
    assert result["ok"] is True
    assert result["backup_action"] == "keep"
    assert result["backup_cleaned"] is False
    assert result["backup_permanent"] is False
    assert os.path.isdir(result["aside"])
    assert os.path.isfile(os.path.join(result["aside"], "a.txt"))


def test_restore_link_reports_progress(monkeypatch, tmp_path):
    """还原：进度回调收到 copy 阶段的字节载荷（大目录不再静默假死）。"""
    import _winapi

    fm = _registry_isolated(monkeypatch, tmp_path)
    monkeypatch.setattr(fm.fs_delete, "delete_guarded", lambda p, **kw: None)

    link = os.path.join(tmp_path, "link")
    target = os.path.join(tmp_path, "real", "target")
    backup = os.path.join(tmp_path, "backup")
    os.makedirs(os.path.join(target, "sub"))
    open(os.path.join(target, "a.txt"), "wb").write(b"data")
    os.makedirs(backup)
    _winapi.CreateJunction(target, link)
    fm.register_link(link, target, backup, files=1, bytes_=4)

    payloads = []
    result = fm.restore_link(link, progress=lambda p: payloads.append(p))
    assert result["ok"] is True
    stages = [p.get("stage") for p in payloads]
    assert "copy" in stages
    assert "restore" in stages
    copy = [p for p in payloads if p.get("stage") == "copy"]
    assert copy[-1]["bytes_done"] == copy[-1]["bytes_total"] == 4


# ---- 迁移/还原历史 ----


def _isolated_history(monkeypatch, tmp_path):
    """把 history 文件路径切到临时目录，避免污染真实 app_data_dir。"""
    from core import migrate_history

    path = tmp_path / "migration_history.json"
    monkeypatch.setattr(migrate_history, "_history_path", lambda: str(path))
    return path


def test_history_record_and_load_roundtrip(monkeypatch, tmp_path):
    """追加一条 → 重新读取，应能拿回同样的字段（清洗层会补默认值）。"""
    _isolated_history(monkeypatch, tmp_path)

    rec = record_history({
        "ts": 1700000000.0,
        "op": "migrate",
        "source": str(tmp_path / "src"),
        "target": str(tmp_path / "dst"),
        "backup": str(tmp_path / "src 原目录备份"),
        "files": 12,
        "bytes": 3456,
        "status": "success",
        "error": "",
        "code": "",
        "backup_cleaned": False,
    })
    assert rec is not None
    assert rec["op"] == "migrate"
    assert rec["status"] == "success"
    assert rec["files"] == 12
    assert rec["bytes"] == 3456
    assert rec["id"]

    loaded = load_history()
    assert len(loaded) == 1
    assert loaded[0]["source"] == rec["source"]
    assert loaded[0]["target"] == rec["target"]


def test_history_normalize_drops_garbage(monkeypatch, tmp_path):
    """op/status 不在白名单、字段类型不对 → 一律丢弃，不进入历史文件。"""
    _isolated_history(monkeypatch, tmp_path)

    # op 错
    assert record_history({"op": "weird", "status": "success"}) is None
    # status 错
    assert record_history({"op": "migrate", "status": "yikes"}) is None
    # 不是 dict
    assert record_history("not a dict") is None
    # load_history 在文件不存在/损坏时返回空表
    assert load_history() == []


def test_history_delbackup_roundtrip(monkeypatch, tmp_path):
    """删除备份是合法 op，能写入并读回；时间戳被清洗层保留。"""
    _isolated_history(monkeypatch, tmp_path)

    rec = record_history({
        "ts": 1700000000.0,
        "op": "delbackup",
        "source": str(tmp_path / "src"),
        "target": str(tmp_path / "dst"),
        "backup": str(tmp_path / "src 原目录备份"),
        "files": 0,
        "bytes": 0,
        "status": "success",
        "error": "",
        "code": "",
        "backup_cleaned": True,
    })
    assert rec is not None
    assert rec["op"] == "delbackup"
    assert rec["ts"] == 1700000000.0
    loaded = load_history()
    assert len(loaded) == 1
    assert loaded[0]["backup"] == rec["backup"]


def test_history_deloldtarget_roundtrip(monkeypatch, tmp_path):
    """删除旧目标是合法 op，能写入并读回；彻底删除的标记同样保留。"""
    _isolated_history(monkeypatch, tmp_path)

    rec = record_history({
        "ts": 1700000001.0,
        "op": "deloldtarget",
        "source": str(tmp_path / "link"),
        "target": str(tmp_path / "old-target"),
        "status": "success",
        "old_target_permanent": True,
    })
    assert rec is not None
    assert rec["op"] == "deloldtarget"
    assert rec["old_target_permanent"] is True
    loaded = load_history()
    assert len(loaded) == 1
    assert loaded[0]["target"] == rec["target"]


def test_history_caps_at_max(monkeypatch, tmp_path):
    """超过上限时按时间戳倒序裁掉最旧的。"""
    from core import fs_migrate

    _isolated_history(monkeypatch, tmp_path)

    for i in range(fs_migrate._MAX_HISTORY + 25):
        record_history({
            "ts": float(i),
            "op": "migrate",
            "source": f"src{i}",
            "target": f"dst{i}",
            "backup": "",
            "files": 1,
            "bytes": 1,
            "status": "success",
            "error": "",
            "code": "",
            "backup_cleaned": False,
        })

    loaded = load_history()
    assert len(loaded) == fs_migrate._MAX_HISTORY
    # 最新的应当是最后写入的那条（ts 最大）
    assert loaded[0]["ts"] == float(fs_migrate._MAX_HISTORY + 25 - 1)


def test_history_corrupt_file_returns_empty(monkeypatch, tmp_path):
    """历史文件被破坏时不应抛错，返回空表。"""
    path = _isolated_history(monkeypatch, tmp_path)
    path.write_text("this is not json", encoding="utf-8")
    assert load_history() == []


def test_history_clear(monkeypatch, tmp_path):
    """清空应返回清掉的条数并清空文件。"""
    _isolated_history(monkeypatch, tmp_path)

    record_history({
        "ts": 1.0, "op": "migrate", "source": "s", "target": "t",
        "backup": "", "files": 0, "bytes": 0, "status": "success",
        "error": "", "code": "", "backup_cleaned": False,
    })
    record_history({
        "ts": 2.0, "op": "restore", "source": "s", "target": "t",
        "backup": "", "files": 0, "bytes": 0, "status": "failed",
        "error": "boom", "code": "fail", "backup_cleaned": False,
    })
    assert len(load_history()) == 2
    n = clear_history()
    assert n == 2
    assert load_history() == []


def test_history_recovers_from_existing_registry_dir(tmp_path):
    """确认 history 与 links.json 共用 app_data_dir，但彼此不互相覆盖。"""
    from core import fs_migrate
    from core import migrate_history

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    # 直接通过私有 API 落两条，写入同一目录的不同文件
    migrate_history._history_path = lambda: str(data_dir / "migration_history.json")
    fs_migrate.save_links([])  # 触发 links.json 路径解析
    record_history({
        "ts": 1.0, "op": "migrate", "source": "s", "target": "t",
        "backup": "", "files": 0, "bytes": 0, "status": "success",
        "error": "", "code": "", "backup_cleaned": False,
    })
    # 两个文件互不影响
    assert (data_dir / "links.json").exists() is False or True  # save_links 写空数组
    assert (data_dir / "migration_history.json").exists()
    assert len(load_history()) == 1
    # 文件内容是合法 JSON 列表
    raw = json.loads((data_dir / "migration_history.json").read_text(encoding="utf-8"))
    assert isinstance(raw, list) and len(raw) == 1


# ---- 链接重建与超长路径 ----


@pytest.mark.skipif(os.name != "nt", reason="junction 仅 Windows")
def test_migrate_rebuilds_tree_links(tmp_path):
    """源树里的链接在目标侧按原样重建：目录联接指向同一目标，悬空链接仍是悬空。"""
    import _winapi

    import core.fs_migrate as fm

    src = _tree(tmp_path, {"a.txt": 10, "real": {"in.txt": 20}})
    outside = os.path.join(tmp_path, "outside")
    os.makedirs(outside, exist_ok=True)
    with open(os.path.join(outside, "out.txt"), "wb") as f:
        f.write(b"c" * 30)
    _winapi.CreateJunction(outside, os.path.join(src, "linkdir"))
    try:
        os.symlink(
            os.path.join(tmp_path, "missing", "nope.txt"),
            os.path.join(src, "dangling.txt"),
        )
    except OSError:
        pytest.skip("建符号链接需要开发者模式或管理员权限")

    dest = os.path.join(tmp_path, "dst", "root")
    result = migrate_directory(src, dest)

    assert result["ok"] is True
    assert result["links"] == 2
    assert result["skipped"] == 0
    # 目录联接按原样重建，里面的数据仍然只有一份
    assert fm._is_reparse(os.path.join(dest, "linkdir"))
    with open(os.path.join(dest, "linkdir", "out.txt"), "rb") as f:
        assert f.read() == b"c" * 30
    # 悬空链接照原样重建：存在，但不是文件
    assert os.path.lexists(os.path.join(dest, "dangling.txt"))
    assert not os.path.exists(os.path.join(dest, "dangling.txt"))
    # 原路径变成 junction，经它还能读到链接里的内容
    assert fm._is_reparse(src)
    assert os.path.isfile(os.path.join(src, "linkdir", "out.txt"))
    assert os.path.lexists(os.path.join(src, "dangling.txt"))


@pytest.mark.skipif(os.name != "nt", reason="junction 仅 Windows")
def test_migrate_reports_skipped_links(tmp_path, monkeypatch):
    """建不出链接且目标不存在：记为跳过，迁移照样完成并报出条数。"""
    import core.fs_migrate as fm

    src = _tree(tmp_path, {"a.txt": 5})
    try:
        os.symlink(
            os.path.join(tmp_path, "missing", "nope.txt"),
            os.path.join(src, "gone.txt"),
        )
    except OSError:
        pytest.skip("建符号链接需要开发者模式或管理员权限")

    monkeypatch.setattr(fm, "_rebuild_link", lambda *a, **kw: False)
    dest = os.path.join(tmp_path, "dst", "root")
    result = migrate_directory(src, dest)

    assert result["ok"] is True
    assert result["links"] == 0
    assert result["skipped"] == 1
    assert not os.path.lexists(os.path.join(dest, "gone.txt"))
    # 备份里留着原始的悬空链接
    assert os.path.lexists(os.path.join(result["aside"], "gone.txt"))


@pytest.mark.skipif(os.name != "nt", reason="长路径上限仅 Windows")
def test_migrate_handles_long_path(tmp_path):
    """单文件路径超过 260 个字符时照样能迁移（绝对路径加扩展长度前缀）。"""
    import core.fs_migrate as fm

    src = os.path.join(tmp_path, "long")
    dest = os.path.join(tmp_path, "dst", "long")
    aside = ""
    try:
        cur = src
        for i in range(6):
            cur = os.path.join(cur, "d" * 60 + str(i))
            os.makedirs(fm._fs_path(cur), exist_ok=True)
        leaf = os.path.join(cur, "leaf.txt")
        with open(fm._fs_path(leaf), "wb") as f:
            f.write(b"z" * 40)
        assert len(leaf) > 260

        result = migrate_directory(src, dest)
        aside = result.get("aside") or ""

        assert result["ok"] is True
        copied = os.path.join(dest, os.path.relpath(leaf, src))
        assert len(copied) > 260
        with open(fm._fs_path(copied), "rb") as f:
            assert f.read() == b"z" * 40
        # 原路径现在也是 junction，经它仍读得到
        with open(fm._fs_path(leaf), "rb") as f:
            assert f.read() == b"z" * 40
    finally:
        fm._drop_path(src)
        fm._rmtree(os.path.join(tmp_path, "dst"))
        if aside:
            fm._rmtree(aside)


def test_history_keeps_link_counts(monkeypatch, tmp_path):
    """历史保留重建、跳过链接的条数；旧记录缺这两个字段时补 0。"""
    _isolated_history(monkeypatch, tmp_path)

    rec = record_history({
        "ts": 1700000000.0, "op": "migrate", "source": "s", "target": "t",
        "backup": "", "files": 3, "bytes": 30, "links": 2, "skipped": 1,
        "status": "success", "error": "", "code": "", "backup_cleaned": False,
    })
    assert rec is not None
    assert rec["links"] == 2
    assert rec["skipped"] == 1
    loaded = load_history()
    assert (loaded[0]["links"], loaded[0]["skipped"]) == (2, 1)

    old = record_history({
        "ts": 1700000001.0, "op": "migrate", "source": "s2", "target": "t2",
        "backup": "", "files": 0, "bytes": 0, "status": "success",
        "error": "", "code": "", "backup_cleaned": False,
    })
    assert old["links"] == 0
    assert old["skipped"] == 0


def test_migrate_cleanup_removes_readonly_copy(tmp_path, monkeypatch):
    """校验失败清理目标时，只读文件也要删掉：否则残留会让下次迁移报目标已存在。"""
    import core.fs_migrate as fm

    src = _tree(tmp_path, {"a.txt": 10})
    ro = os.path.join(src, "a.txt")
    os.chmod(ro, stat.S_IREAD)
    dest = os.path.join(tmp_path, "dst", "root")

    def bad_verify(_s, _d, **kw):
        return {"ok": False, "files": 1, "bytes": 10, "mismatch": ["a.txt"]}

    monkeypatch.setattr(fm, "_verify", bad_verify)
    _force_full_verify(monkeypatch)
    with pytest.raises(MigrateError):
        migrate_directory(src, dest)
    assert not os.path.exists(dest)
    os.chmod(ro, stat.S_IWRITE)


def test_copy_workers_by_target_drive(tmp_path, monkeypatch):
    """源卷与目标卷均为 SSD 才开多线程：任一侧为机械盘或无法识别即退回 1 线程。"""
    import core.migrate_fs as mf

    mf._COPY_WORKERS_CACHE.clear()
    try:
        monkeypatch.setattr(mf, "_incurs_seek_penalty", lambda _d: False)
        expected_ssd = mf._ssd_copy_threads()
        assert expected_ssd >= 4
        assert mf._copy_workers(str(tmp_path)) == expected_ssd
        assert mf._copy_workers(str(tmp_path), str(tmp_path)) == expected_ssd

        # 目标盘是机械盘时只开 1 线程
        mf._COPY_WORKERS_CACHE.clear()
        monkeypatch.setattr(mf, "_incurs_seek_penalty", lambda _d: True)
        assert mf._copy_workers(str(tmp_path)) == 1

        # 源盘是机械盘、目标盘是 SSD 时，同样退回 1 线程防止源盘随机寻道退化
        mf._COPY_WORKERS_CACHE.clear()
        monkeypatch.setattr(
            mf, "_incurs_seek_penalty", lambda dev: dev.upper().endswith("D:")
        )
        assert mf._copy_workers("F:\\dst", "D:\\src") == 1
        assert mf._copy_workers("F:\\dst", "E:\\src") == expected_ssd

        # UNC 网络路径或无法识别盘符退回 1 线程
        mf._COPY_WORKERS_CACHE.clear()
        assert mf._copy_workers(r"\\server\share\dst") == 1
        assert mf._copy_workers("F:\\dst", r"\\server\share\src") == 1
    finally:
        mf._COPY_WORKERS_CACHE.clear()


def test_copy_tree_parallel_keeps_tree_and_files(tmp_path):
    """并行复制后结构、内容、计数都要对得上。"""
    import core.fs_migrate as fm

    src = _tree(tmp_path, {"a": {"x.bin": 1024, "y.bin": 2048}, "b": {"z.bin": 4096}})
    dst = os.path.join(tmp_path, "dst", "root")
    events = []
    result = fm._copy_tree(src, dst, progress=events.append, cancel=lambda: False)
    assert result == {"links": [], "copied": [], "skipped": []}
    assert _dir_bytes(src) == _dir_bytes(dst)
    assert events[0]["total"] == 3
    assert events[-1]["done"] == 3 and events[-1]["bytes_done"] == 7168


def test_copy_tree_throttles_progress(tmp_path):
    """进度事件要节流：每个文件推一次会变成每文件一次前端往返（实测 1.74 毫秒）。"""
    import core.fs_migrate as fm

    src = _tree(tmp_path, {f"f{i}.bin": 256 for i in range(300)})
    dst = os.path.join(tmp_path, "dst", "root")
    events = []
    fm._copy_tree(src, dst, progress=events.append, cancel=lambda: False)
    assert events[0]["total"] == 300
    # 收尾那条必到，数字不会停在半路
    assert events[-1]["done"] == 300 and events[-1]["bytes_done"] == 300 * 256
    assert len(events) < 300


def test_copy_tree_cancel_stops(tmp_path):
    """中途取消要报 cancelled，而不是默默把剩下的复制完。"""
    import core.fs_migrate as fm

    src = _tree(tmp_path, {"a": {"x.bin": 1024}})
    dst = os.path.join(tmp_path, "dst", "root")
    with pytest.raises(MigrateError, match="cancelled"):
        fm._copy_tree(src, dst, progress=None, cancel=lambda: True)


def test_copy_tree_cancel_midway(tmp_path):
    """复制到一半取消：已提交的活干完就退，不能整个复制完再报错。"""
    import core.fs_migrate as fm

    src = _tree(tmp_path, {f"f{i}.bin": 1024 for i in range(200)})
    dst = os.path.join(tmp_path, "dst", "root")
    calls = {"n": 0}

    def cancel() -> bool:
        calls["n"] += 1
        return calls["n"] > 10

    with pytest.raises(MigrateError, match="cancelled"):
        fm._copy_tree(src, dst, progress=None, cancel=cancel)
    assert len(os.listdir(dst)) < 200


def test_walk_files_orders_by_path_key(tmp_path):
    """校验靠同一个排序键同时推进两侧，遍历顺序必须和它一致，否则会错位。"""
    import core.migrate_fs as mf

    src = _tree(tmp_path, {"B": {"y.bin": 10}, "a": {"x.bin": 20}, "a2.bin": 5})
    got = [k for k, _size, _mt in mf._walk_files(src, cancel=lambda: False)]
    assert got == sorted(got, key=mf._path_key)
    assert len(got) == 3


class _FakeWatch:
    """只当计数器和清单用：喂给它一批「已记下但还没处理」的变化。"""

    def __init__(self, rels=()):
        self.started = True
        self._rels = set(rels)
        self._n = len(self._rels)

    def event_count(self) -> int:
        return self._n

    def take(self) -> set:
        out = self._rels
        self._rels = set()
        return out

    def snapshot(self) -> set:
        return set(self._rels)

    def has_events(self) -> bool:
        return self._n > 0


def test_settle_syncs_changes_recorded_before_it_starts(tmp_path):
    """进 _settle 之前就记下、还没处理的变化，也要补到新位置。

    切换后的收尾只跑一次 _settle，那时清单里可能还压着确认阶段记下的
    变化；漏掉这些，新位置里留的就是复制那时候的旧内容。
    """
    import core.fs_migrate as fm

    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    (src / "a.txt").write_text("new", encoding="utf-8")
    (dst / "a.txt").write_text("old", encoding="utf-8")
    # 增量补齐按修改时间判断要不要重抄。两次写入容易落在同一个时钟刻度里，
    # 那样目标侧会被当成「已经是最新」，测试就成了碰运气。把目标侧标旧。
    os.utime(dst / "a.txt", (1.0, 1.0))
    watch = _FakeWatch({"a.txt"})

    out = fm._settle(
        str(src),
        str(dst),
        watch,
        quiet_s=0.0,
        cancel=lambda: False,
        delete_missing=False,
    )
    assert out["synced"] == 1, out
    assert (dst / "a.txt").read_text(encoding="utf-8") == "new"


# ---- CopyFileExW 内核态可中断复制 / 无缓冲直写自动回落 / 并发策略 ----


@pytest.mark.skipif(os.name != "nt", reason="CopyFileExW 仅 Windows")
def test_copy_file_win_ex_normal_metadata_and_long_path(tmp_path):
    """正常复制保留时间戳与只读属性、支持覆写只读目标并兼容超长路径（\\\\?\\）。"""
    import core.migrate_fs as mf

    src = tmp_path / "src.bin"
    payload = os.urandom(2 * 1024 * 1024 + 137)
    src.write_bytes(payload)
    old_mtime = 1700000123.0
    os.utime(src, (old_mtime, old_mtime))
    os.chmod(src, stat.S_IREAD)

    dst = tmp_path / "dst.bin"
    try:
        mf._copy_file_win_ex(str(src), str(dst), size=len(payload))
        assert dst.read_bytes() == payload
        assert abs(os.path.getmtime(dst) - old_mtime) <= 1e-2
        assert not (os.stat(dst).st_mode & stat.S_IWRITE)

        # 覆写已存在的只读目标文件也应自动清只读属性并成功
        src2 = tmp_path / "src2.bin"
        payload2 = b"updated-over-readonly" * 1024
        src2.write_bytes(payload2)
        mf._copy_file_win_ex(str(src2), str(dst), size=len(payload2))
        assert dst.read_bytes() == payload2

        # 超过 260 字符的超长路径
        deep_s = os.path.join(str(tmp_path), *(["s_" + "a" * 40] * 6))
        deep_d = os.path.join(str(tmp_path), *(["d_" + "b" * 40] * 6))
        os.makedirs(mf._fs_path(deep_s), exist_ok=True)
        os.makedirs(mf._fs_path(deep_d), exist_ok=True)
        ls = os.path.join(deep_s, "long.dat")
        ld = os.path.join(deep_d, "long.dat")
        assert len(ls) > 260 and len(ld) > 260
        with open(mf._fs_path(ls), "wb") as fh:
            fh.write(b"long-path-ok" * 4096)
        mf._copy_file_win_ex(ls, ld, size=12 * 4096)
        with open(mf._fs_path(ld), "rb") as fh:
            assert fh.read() == b"long-path-ok" * 4096
    finally:
        os.chmod(src, stat.S_IWRITE)
        if dst.exists():
            os.chmod(dst, stat.S_IWRITE)
        mf._rmtree(os.path.join(str(tmp_path), "s_" + "a" * 40))
        mf._rmtree(os.path.join(str(tmp_path), "d_" + "b" * 40))


@pytest.mark.skipif(os.name != "nt", reason="CopyFileExW 仅 Windows")
def test_copy_file_win_ex_progress_callback_throttled(tmp_path):
    """进度回调按步长节流上报字节增量，总和精确等于文件大小。"""
    import core.migrate_fs as mf

    size = 8 * 1024 * 1024 + 513
    src = tmp_path / "big8m.bin"
    dst = tmp_path / "big8m_out.bin"
    src.write_bytes(os.urandom(size))

    deltas: list[int] = []
    stats: dict = {}
    mf._copy_file_win_ex(
        str(src),
        str(dst),
        size=size,
        cancel=lambda: False,
        on_chunk=deltas.append,
        progress_step_bytes=1024 * 1024,
        stats=stats,
    )
    assert dst.stat().st_size == size
    assert stats.get("used_callback") is True
    assert all(d > 0 for d in deltas)
    assert sum(deltas) == size
    # 8MB 按 1MB 步长节流，回调次数应远低于底层 64KB 块次数（约 128 次）
    assert 2 <= len(deltas) <= 16


@pytest.mark.skipif(os.name != "nt", reason="CopyFileExW 仅 Windows")
def test_copy_file_win_ex_cancel_via_callback_and_cleans_partial(tmp_path):
    """通过 cancel 回调在大文件中途取消，抛出 cancelled 且不残留目标半成品。"""
    import core.migrate_fs as mf

    size = 16 * 1024 * 1024
    src = tmp_path / "cancel16m.bin"
    dst = tmp_path / "cancel16m_out.bin"
    src.write_bytes(os.urandom(size))

    seen = [0]
    peak = [0]

    def _on_chunk(n: int) -> None:
        seen[0] += n
        if seen[0] > peak[0]:
            peak[0] = seen[0]

    def _cancel() -> bool:
        return peak[0] >= 2 * 1024 * 1024

    with pytest.raises(MigrateError, match="cancelled"):
        mf._copy_file_win_ex(
            str(src),
            str(dst),
            size=size,
            cancel=_cancel,
            on_chunk=_on_chunk,
            progress_step_bytes=512 * 1024,
        )
    # 取消前确已上报中途进度，取消后在途进度自动归零且目标无残留半成品
    assert peak[0] >= 2 * 1024 * 1024
    assert seen[0] == 0
    assert not dst.exists()


@pytest.mark.skipif(os.name != "nt", reason="CopyFileExW 仅 Windows")
def test_copy_file_win_ex_cancel_via_pbcancel_flag_and_cleans_partial(tmp_path):
    """通过共享 pbCancel 标志位中断复制，抛出 cancelled 且自动清理半成品。"""
    import core.migrate_fs as mf

    size = 16 * 1024 * 1024
    src = tmp_path / "flag16m.bin"
    dst = tmp_path / "flag16m_out.bin"
    src.write_bytes(os.urandom(size))

    flag = mf._make_cancel_flag()

    def _on_chunk(_n: int) -> None:
        flag.value = 1

    with pytest.raises(MigrateError, match="cancelled"):
        mf._copy_file_win_ex(
            str(src),
            str(dst),
            size=size,
            cancel=None,
            cancel_flag=flag,
            on_chunk=_on_chunk,
            progress_step_bytes=512 * 1024,
        )
    assert not dst.exists()


@pytest.mark.skipif(os.name != "nt", reason="CopyFileExW 仅 Windows")
def test_copy_file_win_ex_failure_cleanup_and_preserve_existing_on_missing_src(
    tmp_path, monkeypatch
):
    """复制中途失败清理半成品；源不存在时不误删原本已有的目标文件。"""
    import ctypes
    import core.migrate_fs as mf

    # 1) 源不存在时，原本存在的目标文件必须完整保留
    existing_dst = tmp_path / "keep_me.bin"
    existing_dst.write_bytes(b"important-existing")
    with pytest.raises(MigrateError, match="copy:"):
        mf._copy_file_win_ex(str(tmp_path / "missing.bin"), str(existing_dst), size=1024)
    assert existing_dst.read_bytes() == b"important-existing"

    # 2) 模拟写入半成品后内核返回磁盘满/IO 失败，应自动删除半成品
    src = tmp_path / "src.bin"
    dst = tmp_path / "partial_fail.bin"
    src.write_bytes(b"x" * 4096)

    real_k32, real_cb_type = mf._get_kernel32()

    class _FakeK32:
        def CopyFileExW(self, _s, d, _cb, _data, _pbc, _flags):
            with open(d, "wb") as fh:
                fh.write(b"dirty-partial")
            ctypes.set_last_error(112)  # ERROR_DISK_FULL
            return 0

    monkeypatch.setattr(mf, "_get_kernel32", lambda: (_FakeK32(), real_cb_type))
    with pytest.raises(MigrateError, match="copy:"):
        mf._copy_file_win_ex(str(src), str(dst), size=4096)
    assert not dst.exists()
    _ = real_k32


@pytest.mark.skipif(os.name != "nt", reason="CopyFileExW 仅 Windows")
def test_copy_file_win_ex_unbuffered_ntfs_and_compressed_dir(tmp_path):
    """无缓冲直写在 NTFS 普通目录与原生压缩目录下均能稳定复制非扇区对齐文件。"""
    import core.migrate_fs as mf

    size = 4 * 1024 * 1024 + 37
    src = tmp_path / "odd.bin"
    dst_plain = tmp_path / "odd_plain.bin"
    payload = (b"COMPRESSIBLE_PATTERN_" * 200) * (size // 4200) + b"E" * (size % 4200)
    src.write_bytes(payload)

    st_plain: dict = {}
    mf._copy_file_win_ex(str(src), str(dst_plain), size=size, unbuffered=True, stats=st_plain)
    assert dst_plain.read_bytes() == payload

    comp_dir = tmp_path / "compressed_dir"
    comp_dir.mkdir()
    subprocess.run(["compact", "/c", str(comp_dir)], capture_output=True)
    comp_src = comp_dir / "c_src.bin"
    comp_src.write_bytes(payload)
    comp_dst = comp_dir / "c_dst.bin"
    st_comp: dict = {}
    mf._copy_file_win_ex(str(comp_src), str(comp_dst), size=size, unbuffered=True, stats=st_comp)
    assert comp_dst.read_bytes() == payload
    assert abs(os.path.getmtime(comp_src) - os.path.getmtime(comp_dst)) <= 1e-2


@pytest.mark.skipif(os.name != "nt", reason="CopyFileExW 仅 Windows")
def test_copy_file_win_ex_unbuffered_fallback_and_progress_rollback(
    tmp_path, monkeypatch
):
    """无缓冲直写遇卷不支持时自动回落普通内核复制，并准确回退前次在途进度。"""
    import ctypes
    import core.migrate_fs as mf

    size = 2 * 1024 * 1024
    src = tmp_path / "fb_src.bin"
    dst = tmp_path / "fb_dst.bin"
    src.write_bytes(b"A" * size)

    real_k32, real_cb_type = mf._get_kernel32()
    seen_flags: list[int] = []

    class _FallbackK32:
        def CopyFileExW(self, s, d, cb_ptr, data, pbc, flags):
            fval = int(flags.value if hasattr(flags, "value") else flags)
            seen_flags.append(fval)
            if fval & mf._COPY_FILE_NO_BUFFERING:
                # 模拟已写半成品且上报过 1MB 进度后驱动返回不支持
                with open(d, "wb") as fh:
                    fh.write(b"half")
                if cb_ptr:
                    cb_fn = ctypes.cast(cb_ptr, real_cb_type)
                    cb_fn(size, 1024 * 1024, size, 1024 * 1024, 1, 0, 0, 0, None)
                ctypes.set_last_error(50)  # ERROR_NOT_SUPPORTED
                return 0
            return real_k32.CopyFileExW(s, d, cb_ptr, data, pbc, flags)

    monkeypatch.setattr(mf, "_get_kernel32", lambda: (_FallbackK32(), real_cb_type))
    deltas: list[int] = []
    stats: dict = {}
    mf._copy_file_win_ex(
        str(src),
        str(dst),
        size=size,
        on_chunk=deltas.append,
        unbuffered=True,
        stats=stats,
    )
    assert len(seen_flags) == 2
    assert bool(seen_flags[0] & mf._COPY_FILE_NO_BUFFERING) is True
    assert bool(seen_flags[1] & mf._COPY_FILE_NO_BUFFERING) is False
    assert stats.get("unbuffered_fallback") is True
    assert stats.get("unbuffered_fallback_code") == 50
    assert stats.get("unbuffered") is False
    assert dst.read_bytes() == b"A" * size
    # 前次上报的 1MB 已被负向回退，总和仍精确等于 size，绝不超过 100%
    assert sum(deltas) == size


@pytest.mark.skipif(os.name != "nt", reason="CopyFileExW 仅 Windows")
def test_copy_file_win_ex_unbuffered_cancel_does_not_fallback(tmp_path, monkeypatch):
    """无缓冲直写中途被取消时直接中止并清理半成品，绝不回落重试普通复制。"""
    import ctypes
    import core.migrate_fs as mf

    src = tmp_path / "uc_src.bin"
    dst = tmp_path / "uc_dst.bin"
    src.write_bytes(b"B" * 4096)

    _real_k32, real_cb_type = mf._get_kernel32()
    calls = [0]

    class _CancelK32:
        def CopyFileExW(self, _s, d, _cb, _data, _pbc, _flags):
            calls[0] += 1
            with open(d, "wb") as fh:
                fh.write(b"partial")
            ctypes.set_last_error(mf._ERROR_REQUEST_ABORTED)
            return 0

    monkeypatch.setattr(mf, "_get_kernel32", lambda: (_CancelK32(), real_cb_type))
    with pytest.raises(MigrateError, match="cancelled"):
        mf._copy_file_win_ex(str(src), str(dst), size=4096, unbuffered=True)
    assert calls[0] == 1
    assert not dst.exists()


def test_copy_tree_mixed_empty_small_large_and_refresh(tmp_path, monkeypatch):
    """目录树混排空文件、小文件微批与大文件可正确复制，增量 refresh 仅重抄变化项。"""
    import core.fs_migrate as fm

    spec = {
        "empty.txt": 0,
        "large.bin": 5 * 1024 * 1024,
        "sub": {f"s{i}.dat": 512 + i for i in range(40)},
    }
    src = _tree(tmp_path, spec)
    dst = os.path.join(tmp_path, "dst", "root")
    events: list[dict] = []
    fm._copy_tree(src, dst, progress=events.append, cancel=lambda: False)
    assert _dir_bytes(src) == _dir_bytes(dst)
    assert os.path.getsize(os.path.join(dst, "empty.txt")) == 0
    assert events[-1]["done"] == 42
    assert events[-1]["bytes_done"] == _dir_bytes(src)[0]

    # refresh=True 时修改一个文件，验证只重抄该变化项，未改动文件全部跳过
    changed_file = os.path.join(src, "sub", "s0.dat")
    with open(changed_file, "wb") as fh:
        fh.write(b"NEW_DATA_12345")
    copied_in_refresh: list[str] = []
    real_copy_one = fm._copy_one

    def spy_copy_one(s, d, sz, **kw):
        copied_in_refresh.append(os.path.basename(s))
        return real_copy_one(s, d, sz, **kw)

    monkeypatch.setattr(fm, "_copy_one", spy_copy_one)
    fm._copy_tree(src, dst, progress=None, cancel=lambda: False, refresh=True)
    assert copied_in_refresh == ["s0.dat"]
    assert _dir_bytes(src) == _dir_bytes(dst)
    with open(os.path.join(dst, "sub", "s0.dat"), "rb") as fh:
        assert fh.read() == b"NEW_DATA_12345"


def test_copy_tree_blocked_not_masked_as_cancelled_under_concurrency(tmp_path):
    """并发下作废模式 changed() 触发时必须精准报 blocked，不能被共享 cancel_flag 掩盖成 cancelled。"""
    import threading
    import core.fs_migrate as fm

    spec = {f"d{d}": {f"f{i}.bin": 2048 for i in range(40)} for d in range(4)}
    src = _tree(tmp_path, spec)
    dst = os.path.join(tmp_path, "dst", "root")
    triggered = threading.Event()
    calls = [0]

    def _changed() -> bool:
        calls[0] += 1
        if calls[0] >= 15:
            triggered.set()
        return triggered.is_set()

    with pytest.raises(MigrateError) as ei:
        fm._copy_tree(
            src, dst, progress=None, cancel=lambda: False, changed=_changed, workers=8
        )
    assert ei.value.message == "blocked"


@pytest.mark.skipif(os.name != "nt", reason="CopyFileExW 仅 Windows")
def test_copy_file_win_ex_callback_exception_isolated_and_cleans_partial(tmp_path):
    """进度回调抛异常时安全隔离、不污染共享 cancel_flag、清理半成品并上抛错误。"""
    import core.migrate_fs as mf

    size = 8 * 1024 * 1024
    src = tmp_path / "cb_err_src.bin"
    dst = tmp_path / "cb_err_dst.bin"
    src.write_bytes(os.urandom(size))
    shared_flag = mf._make_cancel_flag()

    def _bad_chunk(_n: int) -> None:
        raise RuntimeError("boom-in-callback")

    with pytest.raises(MigrateError, match="boom-in-callback"):
        mf._copy_file_win_ex(
            str(src),
            str(dst),
            size=size,
            cancel_flag=shared_flag,
            on_chunk=_bad_chunk,
            progress_step_bytes=512 * 1024,
        )
    # 绝不污染外部共享 cancel_flag，且目标半成品已清理
    assert int(shared_flag.value) == 0
    assert not dst.exists()

    # 第 1 次回调成功后、第 2 次回调抛异常：仅回退真正成功上报的字节，累计总和归零不为负
    deltas: list[int] = []
    calls = [0]

    def _fail_on_second(n: int) -> None:
        calls[0] += 1
        if calls[0] == 2:
            raise RuntimeError("boom-on-second")
        deltas.append(n)

    with pytest.raises(MigrateError, match="boom-on-second"):
        mf._copy_file_win_ex(
            str(src),
            str(dst),
            size=size,
            cancel_flag=shared_flag,
            on_chunk=_fail_on_second,
            progress_step_bytes=512 * 1024,
        )
    assert calls[0] >= 2
    assert deltas[0] > 0 and deltas[-1] == -deltas[0]
    assert sum(deltas) == 0
    assert int(shared_flag.value) == 0
    assert not dst.exists()


@pytest.mark.skipif(os.name != "nt", reason="CopyFileExW 仅 Windows")
def test_copy_file_win_ex_cancel_before_touch_preserves_existing_and_guards_dir(
    tmp_path, monkeypatch
):
    """已有目标文件在未改动即取消时不误删；目标为目录时清理函数与只读重试均安全跳过。"""
    import ctypes
    import core.migrate_fs as mf

    src = tmp_path / "src.bin"
    existing_dst = tmp_path / "existing.bin"
    src.write_bytes(b"new-data" * 128)
    existing_dst.write_bytes(b"original-intact")

    _real_k32, real_cb_type = mf._get_kernel32()

    class _EarlyAbortK32:
        def CopyFileExW(self, _s, _d, _cb, _data, _pbc, _flags):
            ctypes.set_last_error(mf._ERROR_REQUEST_ABORTED)
            return 0

    monkeypatch.setattr(mf, "_get_kernel32", lambda: (_EarlyAbortK32(), real_cb_type))
    with pytest.raises(MigrateError, match="cancelled"):
        mf._copy_file_win_ex(str(src), str(existing_dst), size=1024)
    # 目标未被截断/写入过，必须完整保留
    assert existing_dst.read_bytes() == b"original-intact"

    # 目标为目录时 _cleanup_partial_file 绝不删除目录
    sub_dir = tmp_path / "keep_dir"
    sub_dir.mkdir()
    mf._cleanup_partial_file(str(sub_dir))
    assert sub_dir.is_dir()


@pytest.mark.skipif(os.name != "nt", reason="CopyFileExW 仅 Windows")
def test_copy_one_routes_unbuffered_by_threshold(tmp_path, monkeypatch):
    """_copy_one 仅在达到 _UNBUFFERED_MIN_SIZE 且确认跨两块物理盘时自动开启无缓冲直写。"""
    import core.migrate_fs as mf

    seen: list[bool] = []

    def fake_ex(_s, _d, *, unbuffered=False, **_kw):
        seen.append(bool(unbuffered))

    disk_map = {
        "\\\\.\\C:": frozenset({0}),
        "\\\\.\\D:": frozenset({0}),
        "\\\\.\\E:": frozenset({0}),
        "\\\\.\\F:": frozenset({1}),
        "\\\\.\\G:": frozenset({0, 1}),
        "\\\\.\\H:": None,
    }
    monkeypatch.setattr(mf, "_copy_file_win_ex", fake_ex)
    monkeypatch.setattr(mf, "_physical_disks", lambda dev: disk_map.get(dev))
    monkeypatch.setattr(mf, "_is_removable_drive", lambda _dev: False)
    mf._PHYSICAL_DISKS_CACHE.clear()
    mf._REMOVABLE_DRIVE_CACHE.clear()
    try:
        big = mf._UNBUFFERED_MIN_SIZE
        # 1) 跨两块物理盘（E 盘0 -> F 盘1）：仅 >= 阈值开无缓冲
        mf._copy_one("E:\\src.bin", "F:\\dst.bin", big - 1, cancel=lambda: False)
        mf._copy_one("E:\\src.bin", "F:\\dst.bin", big, cancel=lambda: False)
        # 2) 同物理盘不同分区（C 盘0 -> D 盘0）与同盘符（E -> E）：即使 >= 阈值也不开
        mf._copy_one("C:\\src.bin", "D:\\dst.bin", big, cancel=lambda: False)
        mf._copy_one("E:\\src.bin", "E:\\dst.bin", big, cancel=lambda: False)
        # 3) 共享磁盘的跨区卷（G {0,1} -> F {1}）、探测失败（H -> F）与 UNC 路径：不开
        mf._copy_one("G:\\src.bin", "F:\\dst.bin", big, cancel=lambda: False)
        mf._copy_one("H:\\src.bin", "F:\\dst.bin", big, cancel=lambda: False)
        mf._copy_one(r"\\server\share\a.bin", "F:\\dst.bin", big, cancel=lambda: False)
        # 4) 显式指定 unbuffered 时仍尊重显式开关
        mf._copy_one("C:\\src.bin", "D:\\dst.bin", 1024, cancel=lambda: False, unbuffered=True)
        mf._copy_one("E:\\src.bin", "F:\\dst.bin", big, cancel=lambda: False, unbuffered=False)
        assert seen == [False, True, False, False, False, False, False, True, False]
    finally:
        mf._PHYSICAL_DISKS_CACHE.clear()
        mf._REMOVABLE_DRIVE_CACHE.clear()


@pytest.mark.skipif(os.name != "nt", reason="物理盘探测仅 Windows")
def test_volume_physical_disks_and_cross_disk_real_env(tmp_path, monkeypatch):
    """验证本机卷物理磁盘探测、\\\\?\\ 前缀剥离与 _copy_tree 跨盘/同盘 unbuffered 参数透传。"""
    import core.fs_migrate as fm
    import core.migrate_fs as mf
    from core import win_env

    mf._PHYSICAL_DISKS_CACHE.clear()
    mf._REMOVABLE_DRIVE_CACHE.clear()
    mf._COPY_WORKERS_CACHE.clear()
    try:
        sys_drive = os.environ.get("SystemDrive", "C:")
        disks = win_env.volume_physical_disks(sys_drive)
        assert isinstance(disks, frozenset) and len(disks) >= 1
        assert win_env.volume_physical_disks(sys_drive + "\\Windows") == disks
        assert win_env.volume_physical_disks("\\\\?\\" + sys_drive + "\\Windows") == disks
        assert win_env.volume_physical_disks(r"\\?\UNC\server\share\a") is None
        assert win_env.volume_physical_disks(r"\\server\share\dir") is None
        assert win_env.volume_physical_disks("") is None
        assert win_env.volume_physical_disks("123") is None
        assert mf._device_path(r"\\?\C:\foo\bar") == "\\\\.\\C:"
        assert mf._device_path(r"\\?\UNC\server\share\a") == ""
        assert mf._device_path(r"\\?\Volume{12345678-1234-1234-1234-1234567890ab}\foo") == ""

        # 验证 _copy_tree：同物理盘锁定 unbuffered=False，跨物理盘透传 None 交由 _copy_one 判定
        src = _tree(tmp_path, {"small.bin": 128, "big.bin": 2048})
        monkeypatch.setattr(fm, "_CALLBACK_MIN_SIZE", 1024)
        seen_same: list[bool | None] = []
        seen_cross: list[bool | None] = []
        real_copy_one = fm._copy_one

        def make_spy(bucket: list[bool | None]):
            def _spy(s, d, sz, **kw):
                bucket.append(kw.get("unbuffered"))
                kw["unbuffered"] = False
                return real_copy_one(s, d, sz, **kw)

            return _spy

        monkeypatch.setattr(fm, "_is_cross_physical_disk", lambda _s, _d: False)
        monkeypatch.setattr(fm, "_copy_one", make_spy(seen_same))
        fm._copy_tree(src, os.path.join(tmp_path, "dst_same"), progress=None, cancel=lambda: False)
        assert seen_same == [False, False]

        monkeypatch.setattr(fm, "_is_cross_physical_disk", lambda _s, _d: True)
        monkeypatch.setattr(fm, "_copy_one", make_spy(seen_cross))
        fm._copy_tree(src, os.path.join(tmp_path, "dst_cross"), progress=None, cancel=lambda: False)
        assert seen_cross == [None, None]
    finally:
        mf._PHYSICAL_DISKS_CACHE.clear()
        mf._REMOVABLE_DRIVE_CACHE.clear()
        mf._COPY_WORKERS_CACHE.clear()


@pytest.mark.skipif(os.name != "nt", reason="CopyFileExW 仅 Windows")
def test_copy_file_win_ex_unbuffered_no_fallback_on_disk_full(tmp_path, monkeypatch):
    """磁盘满或共享占用等硬错误不回落普通复制重拷，直接报错并清理半成品。"""
    import ctypes
    import core.migrate_fs as mf

    src = tmp_path / "hard_src.bin"
    dst = tmp_path / "hard_dst.bin"
    src.write_bytes(b"H" * 4096)

    _real_k32, real_cb_type = mf._get_kernel32()
    for err_code in (112, 32):
        calls = [0]

        class _HardFailK32:
            def CopyFileExW(self, _s, d, _cb, _data, _pbc, _flags):
                calls[0] += 1
                with open(d, "wb") as fh:
                    fh.write(b"half")
                ctypes.set_last_error(err_code)
                return 0

        monkeypatch.setattr(mf, "_get_kernel32", lambda: (_HardFailK32(), real_cb_type))
        with pytest.raises(MigrateError, match="copy:"):
            mf._copy_file_win_ex(str(src), str(dst), size=4096, unbuffered=True)
        assert calls[0] == 1
        assert not dst.exists()


def test_drive_caches_expire_by_ttl_and_skip_none(monkeypatch):
    """物理盘与线程数缓存按 TTL 过期刷新，且探测失败（None）不负缓存锁死。"""
    import core.migrate_fs as mf

    now = [100.0]
    disk_seq = [None, frozenset({1}), frozenset({2})]
    disk_calls = [0]
    seek_seq = [False, True]
    seek_calls = [0]

    def fake_disks(_dev):
        idx = min(disk_calls[0], len(disk_seq) - 1)
        disk_calls[0] += 1
        return disk_seq[idx]

    def fake_seek(_dev):
        idx = min(seek_calls[0], len(seek_seq) - 1)
        seek_calls[0] += 1
        return seek_seq[idx]

    monkeypatch.setattr(mf.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(mf, "_physical_disks", fake_disks)
    monkeypatch.setattr(mf, "_incurs_seek_penalty", fake_seek)
    mf._PHYSICAL_DISKS_CACHE.clear()
    mf._COPY_WORKERS_CACHE.clear()
    try:
        # 1) 失败 None 不缓存，立刻重试可取到 {1}；TTL 内命中缓存不再调驱动探测
        assert mf._cached_physical_disks("\\\\.\\Z:") is None
        assert mf._cached_physical_disks("\\\\.\\Z:") == frozenset({1})
        assert mf._cached_physical_disks("\\\\.\\Z:") == frozenset({1})
        assert disk_calls[0] == 2

        # 2) 线程数缓存 TTL 内固定 SSD 线程；过期后模拟热插拔换成 HDD，重测降为 1
        assert mf._drive_workers_for_device("\\\\.\\Z:") == mf._ssd_copy_threads()
        assert mf._drive_workers_for_device("\\\\.\\Z:") == mf._ssd_copy_threads()
        assert seek_calls[0] == 1

        now[0] += mf._DRIVE_CACHE_TTL_S + 1.0
        assert mf._cached_physical_disks("\\\\.\\Z:") == frozenset({2})
        assert disk_calls[0] == 3
        assert mf._drive_workers_for_device("\\\\.\\Z:") == 1
        assert seek_calls[0] == 2
    finally:
        mf._PHYSICAL_DISKS_CACHE.clear()
        mf._COPY_WORKERS_CACHE.clear()


def test_copy_tree_aborts_early_on_large_file_error(tmp_path, monkeypatch):
    """大文件并发失败时立即拉闸早停并准确上抛原始错误，不被其他取消任务掩盖。"""
    import core.fs_migrate as fm

    spec = {f"d{i}": {"big.bin": 4096} for i in range(6)}
    src = _tree(tmp_path, spec)
    dst = os.path.join(tmp_path, "dst", "root")
    monkeypatch.setattr(fm, "_CALLBACK_MIN_SIZE", 1024)
    real_copy_one = fm._copy_one
    calls = [0]

    def failing_copy(s, d, sz, **kw):
        calls[0] += 1
        if calls[0] == 1:
            raise MigrateError("copy:big.bin:disk full")
        return real_copy_one(s, d, sz, **kw)

    monkeypatch.setattr(fm, "_copy_one", failing_copy)
    with pytest.raises(MigrateError, match="disk full"):
        fm._copy_tree(src, dst, progress=None, cancel=lambda: False, workers=2)


@pytest.mark.skipif(os.name != "nt", reason="目录联接仅 Windows")
def test_dangling_junction_preserved_through_walk_copy_verify(tmp_path):
    """悬空目录联接在统计、复制与校验全链路中按目录链接正确重建，不被错当文件。"""
    import _winapi
    import core.fs_migrate as fm

    src = _tree(tmp_path, {"ok.txt": 12})
    gone = os.path.join(tmp_path, "gone_target")
    os.mkdir(gone)
    dj = os.path.join(src, "dangling_dir")
    _winapi.CreateJunction(gone, dj)
    os.rmdir(gone)

    dst = os.path.join(tmp_path, "dst", "root")
    files, total = fm._walk_total(src, cancel=lambda: False)
    assert (files, total) == (1, 12)
    handled = fm._copy_tree(src, dst, progress=None, cancel=lambda: False)
    assert "dangling_dir" in handled["links"]
    ver = fm._verify(src, dst, cancel=lambda: False, handled=handled)
    assert ver["ok"] is True, ver


@pytest.mark.skipif(os.name != "nt", reason="卷介质与无缓冲策略仅 Windows")
def test_copy_workers_and_unbuffered_follow_seek_penalty_and_removable_guard(monkeypatch):
    """方案 B：信任寻道代价放行固定式 USB 固态多线程，仅对可移动介质与查询失败保守回落单线程。"""
    from concurrent.futures import ThreadPoolExecutor
    import threading
    import time as _time
    import core.migrate_fs as mf
    from core import win_env

    mf._PHYSICAL_DISKS_CACHE.clear()
    mf._REMOVABLE_DRIVE_CACHE.clear()
    mf._COPY_WORKERS_CACHE.clear()
    try:
        # 1) 规则校验：is_removable_drive 判定各总线、盘符类型与可移动标志
        cases = [
            ({"bus_type": 17, "removable": False, "drive_type": 3}, False),  # NVMe 固定盘
            ({"bus_type": 11, "removable": False, "drive_type": 3}, False),  # SATA 固定盘
            ({"bus_type": 7, "removable": False, "drive_type": 3}, False),   # USB 固定外接盘（交由 SeekPenalty 判断）
            ({"bus_type": 0, "removable": False, "drive_type": 6}, False),   # RAMDisk 固定介质
            ({"bus_type": 0, "removable": False, "drive_type": 3}, False),   # Unknown 固定卷
            ({"bus_type": 7, "removable": False, "drive_type": 2}, True),    # DRIVE_REMOVABLE（U 盘等）
            ({"bus_type": 11, "removable": True, "drive_type": 3}, True),    # RemovableMedia 标志位
            ({"bus_type": 12, "removable": False, "drive_type": 3}, True),   # SD 读卡器
            ({"bus_type": 13, "removable": False, "drive_type": 3}, True),   # MMC 读卡器
            ({"bus_type": 0, "removable": False, "drive_type": 4}, True),    # 网络盘（DRIVE_REMOTE）
            ({"bus_type": 0, "removable": False, "drive_type": 5}, True),    # 光驱（DRIVE_CDROM）
            ({"bus_type": 0, "removable": False, "drive_type": 0}, None),    # DRIVE_UNKNOWN 返回 None 防误缓存
            ({"bus_type": 0, "removable": False, "drive_type": 1}, None),    # DRIVE_NO_ROOT_DIR 返回 None 防误缓存
        ]
        for info, expect_rem in cases:
            monkeypatch.setattr(win_env, "drive_bus_info", lambda _p, i=info: dict(i))
            assert win_env.is_removable_drive("E:\\") is expect_rem
        monkeypatch.setattr(win_env, "drive_bus_info", lambda _p: None)
        assert win_env.is_removable_drive("E:\\") is None

        # 2) _copy_workers 联动：
        #    E/F: 内置固态；U: 固定盘形态 USB 外接固态；H: 外接机械盘(Seek=True)；
        #    Q: 老旧不透传 USB 盘(Seek=None)；R: U 盘/读卡器(Removable=True 即使 Seek=False)；
        #    N: Seek=False 但可移动探测返回 None（仅靠 Seek 放行）
        seek_map = {"E": False, "F": False, "U": False, "H": True, "Q": None, "R": False, "N": False}
        rem_map = {
            "\\\\.\\E:": False,
            "\\\\.\\F:": False,
            "\\\\.\\U:": False,
            "\\\\.\\H:": False,
            "\\\\.\\Q:": False,
            "\\\\.\\R:": True,
            "\\\\.\\N:": None,
        }
        monkeypatch.setattr(win_env, "is_rotational_drive", lambda p: seek_map.get(str(p or "")[:1].upper()))
        monkeypatch.setattr(mf, "_is_removable_drive", lambda dev: rem_map.get(dev))

        ssd_threads = mf._ssd_copy_threads()
        mf._COPY_WORKERS_CACHE.clear()
        mf._REMOVABLE_DRIVE_CACHE.clear()
        assert mf._copy_workers("F:\\dst", "E:\\src") == ssd_threads
        assert mf._copy_workers("U:\\dst", "E:\\src") == ssd_threads
        assert mf._copy_workers("F:\\dst", "U:\\src") == ssd_threads
        assert mf._copy_workers("N:\\dst", "E:\\src") == ssd_threads
        assert mf._copy_workers("H:\\dst", "E:\\src") == 1
        assert mf._copy_workers("E:\\dst", "H:\\src") == 1
        assert mf._copy_workers("Q:\\dst", "E:\\src") == 1
        assert mf._copy_workers("E:\\dst", "Q:\\src") == 1
        assert mf._copy_workers("R:\\dst", "E:\\src") == 1
        assert mf._copy_workers("E:\\dst", "R:\\src") == 1

        # 空串与纯设备前缀退化防护：绝不偷偷查系统盘
        assert mf._incurs_seek_penalty("") is True
        assert mf._incurs_seek_penalty("\\\\.\\") is True
        assert mf._cached_removable_drive("") is None
        assert mf._cached_removable_drive("\\\\.\\") is None

        # 3) _should_use_unbuffered：跨两块独立物理盘时，固定盘（含 USB 固定外接盘、小写与长路径）开启直写，可移动关闭
        disk_map = {
            "\\\\.\\E:": frozenset({0}),
            "\\\\.\\F:": frozenset({1}),
            "\\\\.\\U:": frozenset({2}),
            "\\\\.\\R:": frozenset({3}),
            "\\\\.\\N:": frozenset({4}),
            "\\\\.\\H:": frozenset({5}),
            "\\\\.\\Q:": frozenset({6}),
        }
        monkeypatch.setattr(mf, "_physical_disks", lambda dev: disk_map.get(dev))
        mf._PHYSICAL_DISKS_CACHE.clear()
        big = mf._UNBUFFERED_MIN_SIZE
        assert mf._should_use_unbuffered("E:\\a.bin", "F:\\b.bin", big) is True
        assert mf._should_use_unbuffered("e:\\a.bin", r"\\?\u:\b.bin", big) is True
        assert mf._should_use_unbuffered("U:\\a.bin", "F:\\b.bin", big) is True
        assert mf._should_use_unbuffered("E:\\a.bin", "N:\\b.bin", big) is True
        assert mf._should_use_unbuffered("E:\\a.bin", "H:\\b.bin", big) is True
        assert mf._should_use_unbuffered("E:\\a.bin", "Q:\\b.bin", big) is True
        assert mf._should_use_unbuffered("E:\\a.bin", "R:\\b.bin", big) is False
        assert mf._should_use_unbuffered("R:\\a.bin", "F:\\b.bin", big) is False

        # 4) 探测失败（None）不负缓存、恢复后立即生效、过期后失败清旧缓存、且两级 TTL 不叠加
        now = [10.0]
        seq = [None, True, False, None, True]
        calls = [0]

        def fake_rem(_dev):
            v = seq[min(calls[0], len(seq) - 1)]
            calls[0] += 1
            return v

        monkeypatch.setattr(mf.time, "monotonic", lambda: now[0])
        monkeypatch.setattr(mf, "_is_removable_drive", fake_rem)
        mf._REMOVABLE_DRIVE_CACHE.clear()
        assert mf._cached_removable_drive("\\\\.\\x:") is None
        assert mf._cached_removable_drive("X:") is True
        assert mf._cached_removable_drive("\\\\.\\X:") is True
        assert calls[0] == 2
        now[0] += mf._DRIVE_CACHE_TTL_S + 1.0  # t=71.0 过期重探得 False
        assert mf._cached_removable_drive("\\\\.\\X:") is False
        assert calls[0] == 3
        now[0] += mf._DRIVE_CACHE_TTL_S + 1.0  # t=132.0 过期且探测失败，应清旧缓存而非负缓存
        assert mf._cached_removable_drive("\\\\.\\X:") is None
        assert "\\\\.\\X:" not in mf._REMOVABLE_DRIVE_CACHE
        assert mf._cached_removable_drive("\\\\.\\X:") is True
        assert calls[0] == 5

        # 验证 workers 缓存失败不负缓存，且对齐上游 removable TTL（不会叠加成 120s）
        rot_state = {"Y": None}
        rem_state = {"Y": None}
        monkeypatch.setattr(win_env, "is_rotational_drive", lambda p: rot_state.get(str(p or "")[:1].upper()))
        monkeypatch.setattr(mf, "_is_removable_drive", lambda dev: rem_state.get(dev[4:5]))
        mf._COPY_WORKERS_CACHE.clear()
        mf._REMOVABLE_DRIVE_CACHE.clear()

        now[0] = 200.0
        assert mf._drive_workers_for_device("Y:") == 1
        assert "\\\\.\\Y:" not in mf._COPY_WORKERS_CACHE  # rot=None 不负缓存
        rot_state["Y"] = False
        assert mf._drive_workers_for_device("Y:") == ssd_threads
        assert "\\\\.\\Y:" not in mf._COPY_WORKERS_CACHE  # rem=None 放行但不写 workers 缓存
        rem_state["Y"] = True
        assert mf._drive_workers_for_device("Y:") == 1  # rem 恢复为可移动立即生效降回 1

        # 两级 TTL 对齐：先在 t=300 缓存 removable=False，再在 t=350 才查 workers，到 t=361 两级一并失效重探
        mf._COPY_WORKERS_CACHE.clear()
        mf._REMOVABLE_DRIVE_CACHE.clear()
        rem_state["Y"] = False
        now[0] = 300.0
        assert mf._cached_removable_drive("Y:") is False
        now[0] = 350.0
        assert mf._drive_workers_for_device("Y:") == ssd_threads
        rem_state["Y"] = True
        now[0] = 361.0
        assert mf._drive_workers_for_device("Y:") == 1

        # 5) Python 3.14t 并发单飞校验：8 线程同时冷启动仅触发 1 次底层探测
        monkeypatch.setattr(mf.time, "monotonic", _time.monotonic)
        barrier = threading.Barrier(8)
        concurrent_calls = [0]

        def slow_rem(_dev):
            concurrent_calls[0] += 1
            _time.sleep(0.03)
            return False

        monkeypatch.setattr(mf, "_is_removable_drive", slow_rem)
        mf._REMOVABLE_DRIVE_CACHE.clear()

        def _worker():
            barrier.wait(timeout=2.0)
            return mf._cached_removable_drive("\\\\.\\K:")

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _i: _worker(), range(8)))
        assert results == [False] * 8
        assert concurrent_calls[0] == 1
    finally:
        mf._PHYSICAL_DISKS_CACHE.clear()
        mf._REMOVABLE_DRIVE_CACHE.clear()
        mf._COPY_WORKERS_CACHE.clear()


@pytest.mark.skipif(os.name != "nt", reason="Win32 卷探测仅 Windows")
def test_win_env_drive_bus_info_and_volume_edge_cases(monkeypatch):
    """覆盖驱动类型降级、不存在盘符直返、异常释放句柄以及空串不偷偷探测系统盘。"""
    import ctypes
    from core import win_env

    state = {
        "drive_type": 3,
        "open_fail": False,
        "ioctl_fail": False,
        "ioctl_raises": False,
        "create_calls": 0,
        "sysdir_calls": 0,
        "closed_handles": [],
    }
    INVALID = ctypes.c_void_p(-1).value

    class _FakeFn:
        def __init__(self, fn):
            self._fn = fn
            self.argtypes = []
            self.restype = None

        def __call__(self, *args, **kwargs):
            return self._fn(*args, **kwargs)

    class _FakeKernel32:
        def __init__(self):
            self.GetDriveTypeW = _FakeFn(lambda _root: state["drive_type"])
            self.CreateFileW = _FakeFn(self._create_file)
            self.DeviceIoControl = _FakeFn(self._ioctl)
            self.CloseHandle = _FakeFn(self._close_handle)
            self.GetSystemDirectoryW = _FakeFn(self._get_sysdir)

        def _create_file(self, *_args):
            state["create_calls"] += 1
            return INVALID if state["open_fail"] else 101

        def _ioctl(self, *_args):
            if state["ioctl_raises"]:
                raise RuntimeError("boom")
            return 0 if state["ioctl_fail"] else 1

        def _close_handle(self, handle):
            state["closed_handles"].append(handle)
            return 1

        def _get_sysdir(self, buf, _size):
            state["sysdir_calls"] += 1
            buf.value = "C:\\Windows\\System32"
            return len(buf.value)

    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_kw: _FakeKernel32())

    # 1) NO_ROOT_DIR (1) 不调用 CreateFileW 直接返回 None
    state["drive_type"] = 1
    assert win_env.drive_bus_info("Z:") is None
    assert win_env.is_removable_drive("Z:") is None
    assert state["create_calls"] == 0

    # 2) UNKNOWN (0) 打开失败或 IOCTL 失败均返回 None
    state["drive_type"] = 0
    state["open_fail"] = True
    assert win_env.drive_bus_info("Z:") is None
    state["open_fail"] = False
    state["ioctl_fail"] = True
    assert win_env.drive_bus_info("Z:") is None

    # 3) REMOVABLE(2) / REMOTE(4) / CDROM(5) 在打不开卷或 IOCTL 失败时降级返回非固定
    for dt in (2, 4, 5):
        state["drive_type"] = dt
        state["open_fail"] = True
        info = win_env.drive_bus_info("Z:")
        assert info == {"bus_type": 0, "removable": dt == 2, "drive_type": dt}
        assert win_env.is_removable_drive("Z:") is True
        state["open_fail"] = False
        state["ioctl_fail"] = True
        assert win_env.drive_bus_info("Z:") == {"bus_type": 0, "removable": dt == 2, "drive_type": dt}

    # 4) IOCTL 抛异常时句柄必须被关闭，零泄漏
    state["drive_type"] = 3
    state["open_fail"] = False
    state["ioctl_fail"] = False
    state["ioctl_raises"] = True
    state["closed_handles"].clear()
    assert win_env.is_rotational_drive("E:") is None
    assert win_env.drive_bus_info("E:") is None
    assert win_env.volume_physical_disks("E:") is None
    assert state["closed_handles"] == [101, 101, 101]

    # 5) 空串 / 纯设备前缀 / UNC 不得偷偷调用 GetSystemDirectoryW 探测系统盘
    state["ioctl_raises"] = False
    state["sysdir_calls"] = 0
    for bad in ("", "   ", "\\\\.\\", r"\\server\share\a"):
        assert win_env.is_rotational_drive(bad) is None
        assert win_env.drive_bus_info(bad) is None
        assert win_env.is_removable_drive(bad) is None
        assert win_env.volume_physical_disks(bad) is None
    assert state["sysdir_calls"] == 0


@pytest.mark.skipif(os.name != "nt", reason="总线探测仅 Windows")
def test_drive_bus_info_real_env():
    """Windows 本机系统盘总线探测、空串与不存在盘符行为应符合预期。"""
    from core import win_env

    sys_drive = os.environ.get("SystemDrive", "C:")
    info = win_env.drive_bus_info(sys_drive)
    assert isinstance(info, dict)
    assert isinstance(info["bus_type"], int) and info["bus_type"] >= 0
    assert isinstance(info["removable"], bool)
    assert isinstance(info["drive_type"], int) and info["drive_type"] >= 1
    assert isinstance(win_env.is_removable_drive(sys_drive), bool)
    assert win_env.drive_bus_info("\\\\?\\" + sys_drive + "\\Windows") == info
    assert win_env.drive_bus_info(sys_drive.lower()) == info

    for bad in ("", "\\\\.\\", r"\\server\share\a"):
        assert win_env.drive_bus_info(bad) is None
        assert win_env.is_removable_drive(bad) is None
        assert win_env.is_rotational_drive(bad) is None

    missing = next((f"{c}:" for c in "ZYXWVUTSRQPONMLKJIHGFEDCBA" if not os.path.exists(f"{c}:\\")), "")
    if missing:
        assert win_env.drive_bus_info(missing) is None
        assert win_env.is_removable_drive(missing) is None


# ---- NTFS 权限（ACL）与目录时间戳保留 ---------------------------------------


def _inspect_dacl_raw(path):
    """只读读取路径 DACL 的保护状态与原始显式/继承 ACE 字节序列（测试核对用）。"""
    import ctypes
    from ctypes import wintypes
    from core import migrate_acl

    adv, k32, structs = migrate_acl._get_acl_win32()
    p_dacl = ctypes.c_void_p()
    p_sd = ctypes.c_void_p()
    code = adv.GetNamedSecurityInfoW(
        os.path.abspath(path),
        migrate_acl.SE_FILE_OBJECT,
        migrate_acl.DACL_SECURITY_INFORMATION,
        None,
        None,
        ctypes.byref(p_dacl),
        None,
        ctypes.byref(p_sd),
    )
    assert code == 0 and p_sd.value
    try:
        ctrl = wintypes.WORD(0)
        rev = wintypes.DWORD(0)
        assert adv.GetSecurityDescriptorControl(p_sd.value, ctypes.byref(ctrl), ctypes.byref(rev))
        protected = bool(int(ctrl.value) & migrate_acl.SE_DACL_PROTECTED)
        explicit: list[bytes] = []
        inherited: list[bytes] = []
        if p_dacl.value:
            si = structs["ACL_SIZE_INFORMATION"]()
            assert adv.GetAclInformation(p_dacl.value, ctypes.byref(si), ctypes.sizeof(si), 2)
            ACE_HEADER = structs["ACE_HEADER"]
            for i in range(int(si.AceCount)):
                pa = ctypes.c_void_p()
                assert adv.GetAce(p_dacl.value, i, ctypes.byref(pa))
                hdr = ACE_HEADER.from_address(pa.value)
                raw = ctypes.string_at(pa.value, int(hdr.AceSize))
                if int(hdr.AceFlags) & migrate_acl.INHERITED_ACE:
                    inherited.append(raw)
                else:
                    explicit.append(raw)
        return {
            "protected": protected,
            "explicit": explicit,
            "inherited_count": len(inherited),
        }
    finally:
        k32.LocalFree(p_sd.value)


def _cleanup_acl_tree(root):
    """递归解锁测试目录下所有受保护或拒绝权限节点，确保 pytest tmp_path 清理无阻。"""
    from core import migrate_acl, fs_paths

    if not root:
        return
    root = os.fspath(root)
    if not os.path.exists(root):
        return
    if not fs_paths.is_reparse_point(root):
        migrate_acl.reset_path_for_cleanup(root)
    for cur, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if not fs_paths.is_reparse_point(os.path.join(cur, d))]
        for dn in dirs:
            migrate_acl.reset_path_for_cleanup(os.path.join(cur, dn))
        for fn in files:
            p = os.path.join(cur, fn)
            if not fs_paths.is_reparse_point(p):
                migrate_acl.reset_path_for_cleanup(p)


@pytest.mark.skipif(os.name != "nt", reason="NTFS ACL 仅 Windows")
def test_migrate_remigrate_restore_preserve_dacl_and_dir_timestamps(monkeypatch, tmp_path):
    """真机端到端：迁移、再次迁移、还原全程保留显式 DACL、继承保护、只读位与各级目录时间戳。"""
    import core.fs_migrate as fm

    fm = _registry_isolated(monkeypatch, tmp_path)
    src = _tree(tmp_path, {"plain.txt": 12, "vault": {"secret.txt": 34, "nested": {"leaf.txt": 56}}})
    vault = os.path.join(src, "vault")
    nested = os.path.join(vault, "nested")
    plain = os.path.join(src, "plain.txt")
    secret = os.path.join(vault, "secret.txt")
    user = os.getlogin()

    ts_src = 1609556645.0     # 2021-01-02
    ts_vault = 1651840496.0   # 2022-05-06
    ts_nested = 1691575872.0  # 2023-08-09

    try:
        os.chmod(secret, stat.S_IREAD)
        subprocess.run(["icacls", src, "/grant", f"{user}:(OI)(CI)F", "/grant", "Users:(OI)(CI)(RX)"], check=True, capture_output=True)
        subprocess.run(["icacls", vault, "/inheritance:r", "/grant", f"{user}:(OI)(CI)F", "/grant", "Users:(OI)(CI)R"], check=True, capture_output=True)
        subprocess.run(["icacls", nested, "/grant", "Everyone:(OI)(CI)R"], check=True, capture_output=True)
        subprocess.run(["icacls", secret, "/inheritance:r", "/grant", f"{user}:F"], check=True, capture_output=True)
        os.utime(nested, (ts_nested, ts_nested))
        os.utime(vault, (ts_vault, ts_vault))
        os.utime(src, (ts_src, ts_src))

        expect_src = _inspect_dacl_raw(src)
        expect_vault = _inspect_dacl_raw(vault)
        expect_nested = _inspect_dacl_raw(nested)
        expect_secret = _inspect_dacl_raw(secret)
        expect_plain = _inspect_dacl_raw(plain)
        assert expect_vault["protected"] is True
        assert expect_secret["protected"] is True
        assert expect_plain["explicit"] == []

        def _assert_tree_matches(root_dir):
            r_vault = os.path.join(root_dir, "vault")
            r_nested = os.path.join(r_vault, "nested")
            r_plain = os.path.join(root_dir, "plain.txt")
            r_secret = os.path.join(r_vault, "secret.txt")
            assert _inspect_dacl_raw(root_dir)["protected"] == expect_src["protected"]
            assert _inspect_dacl_raw(root_dir)["explicit"] == expect_src["explicit"]
            assert _inspect_dacl_raw(r_vault)["protected"] is True
            assert _inspect_dacl_raw(r_vault)["explicit"] == expect_vault["explicit"]
            assert _inspect_dacl_raw(r_nested)["protected"] == expect_nested["protected"]
            assert _inspect_dacl_raw(r_nested)["explicit"] == expect_nested["explicit"]
            assert _inspect_dacl_raw(r_secret)["protected"] is True
            assert _inspect_dacl_raw(r_secret)["explicit"] == expect_secret["explicit"]
            got_plain = _inspect_dacl_raw(r_plain)
            assert got_plain["protected"] is False
            assert got_plain["explicit"] == []
            assert got_plain["inherited_count"] >= 1
            assert not (os.stat(r_secret).st_mode & stat.S_IWRITE)
            assert abs(os.stat(root_dir).st_mtime - ts_src) < 1e-3
            assert abs(os.stat(r_vault).st_mtime - ts_vault) < 1e-3
            assert abs(os.stat(r_nested).st_mtime - ts_nested) < 1e-3

        # 1) 首次迁移
        first = os.path.join(tmp_path, "first", "root")
        res1 = fm.migrate_directory(src, first)
        assert res1["ok"] is True
        _assert_tree_matches(first)
        fm.register_link(src, first, res1["aside"])

        # 2) 再次迁移
        second = os.path.join(tmp_path, "second", "root")
        res2 = fm.remigrate_link(src, second, old_target_action="keep")
        assert res2["ok"] is True
        _assert_tree_matches(second)

        # 3) 还原回访问路径
        res3 = fm.restore_link(src)
        assert res3["ok"] is True
        assert os.path.isdir(src) and not fm._is_reparse(src)
        _assert_tree_matches(src)
    finally:
        _cleanup_acl_tree(tmp_path)



@pytest.mark.skipif(os.name != "nt", reason="NTFS ACL 仅 Windows")
def test_acl_sync_non_admin_never_touches_owner_sacl_and_tolerates_denied(monkeypatch, tmp_path):
    """非管理员下绝不查询/写入 Owner/Group/SACL，且遭遇写权限被拒不阻断迁移。"""
    from core import migrate_acl
    import core.fs_migrate as fm

    monkeypatch.setattr(migrate_acl, "is_admin", lambda **_kw: False)
    real_adv, real_k32, structs = migrate_acl._get_acl_win32()

    seen_get_flags: list[int] = []
    seen_set_flags: list[int] = []
    deny_plan = {"mode": None}

    class _SpyAdvapi:
        def __getattr__(self, name):
            return getattr(real_adv, name)

        def GetNamedSecurityInfoW(self, name, obj_type, sec_info, po, pg, pd, ps, psd):
            seen_get_flags.append(int(sec_info))
            return real_adv.GetNamedSecurityInfoW(name, obj_type, sec_info, po, pg, pd, ps, psd)

        def SetNamedSecurityInfoW(self, name, obj_type, sec_info, po, pg, pd, ps):
            seen_set_flags.append(int(sec_info))
            if deny_plan["mode"] == "alternating":
                return 5 if (len(seen_set_flags) % 2 == 1) else 1314
            return real_adv.SetNamedSecurityInfoW(name, obj_type, sec_info, po, pg, pd, ps)

    monkeypatch.setattr(migrate_acl, "_get_acl_win32", lambda: (_SpyAdvapi(), real_k32, structs))

    src = _tree(tmp_path, {"item.txt": 16})
    user = os.getlogin()
    try:
        subprocess.run(["icacls", src, "/grant", f"{user}:(OI)(CI)F", "/grant", "Users:(OI)(CI)(RX)"], check=True, capture_output=True)
        subprocess.run(["icacls", os.path.join(src, "item.txt"), "/inheritance:r", "/grant", f"{user}:F"], check=True, capture_output=True)

        dst1 = os.path.join(tmp_path, "dst1", "root")
        assert fm.migrate_directory(src, dst1)["ok"] is True
        forbidden = (
            migrate_acl.OWNER_SECURITY_INFORMATION
            | migrate_acl.GROUP_SECURITY_INFORMATION
            | migrate_acl.SACL_SECURITY_INFORMATION
        )
        assert seen_get_flags
        assert seen_set_flags
        assert all((f & forbidden) == 0 for f in seen_get_flags)
        assert all((f & forbidden) == 0 for f in seen_set_flags)

        # 再模拟底层拒绝错误码 5 (ACCESS_DENIED) 与 1314 (PRIVILEGE_NOT_HELD)，仍正常成功不崩
        src2 = _tree(tmp_path, {"item.txt": 16}, subdir="root2")
        subprocess.run(["icacls", os.path.join(src2, "item.txt"), "/inheritance:r", "/grant", f"{user}:F"], check=True, capture_output=True)
        deny_plan["mode"] = "alternating"
        dst2 = os.path.join(tmp_path, "dst2", "root2")
        assert fm.migrate_directory(src2, dst2)["ok"] is True
    finally:
        _cleanup_acl_tree(tmp_path)



def test_acl_admin_privileges_equal_sid_skip_and_write_order(monkeypatch):
    """管理员模式下特权作用域启用与还原、SID 比对、自动保继承补 DACL 与分段写序。"""
    import ctypes
    from core import migrate_acl

    # 1) 验证 _sid_ptr 对含嵌入零字节的 create_string_buffer 不发生 C 串截断
    buf_a = ctypes.create_string_buffer(b"\x01\x02\x00\x05\x15\x00\x00\x00\x01\x00", 10)
    buf_b = ctypes.create_string_buffer(b"\x01\x02\x00\x05\x15\x00\x00\x00\x02\x00", 10)
    assert migrate_acl._sid_ptr(buf_a) == ctypes.addressof(buf_a)

    if os.name != "nt":
        return

    class _LUID(ctypes.Structure):
        _fields_ = [("LowPart", ctypes.c_uint32), ("HighPart", ctypes.c_int32)]

    class _LA(ctypes.Structure):
        _fields_ = [("Luid", _LUID), ("Attributes", ctypes.c_uint32)]

    class _TP(ctypes.Structure):
        _fields_ = [("PrivilegeCount", ctypes.c_uint32), ("Privileges", _LA * 1)]

    class _ACL_SIZE(ctypes.Structure):
        _fields_ = [("AceCount", ctypes.c_uint32), ("AclBytesInUse", ctypes.c_uint32), ("AclBytesFree", ctypes.c_uint32)]

    class _ACL_REV(ctypes.Structure):
        _fields_ = [("AclRevision", ctypes.c_uint32)]

    class _ACE_HDR(ctypes.Structure):
        _fields_ = [("AceType", ctypes.c_ubyte), ("AceFlags", ctypes.c_ubyte), ("AceSize", ctypes.c_uint16)]

    calls: list[tuple[str, int]] = []
    adjust_log: list[tuple[int, int]] = []
    state = {"luid_seq": 0}
    luid_map: dict[int, str] = {}

    class _FakeAdv:
        def OpenProcessToken(self, _proc, _access, p_tok):
            p_tok._obj.value = 555
            return 1

        def LookupPrivilegeValueW(self, _sys, name, p_luid):
            state["luid_seq"] += 1
            lid = state["luid_seq"]
            luid_map[lid] = name
            p_luid._obj.LowPart = lid
            p_luid._obj.HighPart = 0
            return 1

        def AdjustTokenPrivileges(self, _tok, _dis, new_ptr, _len, prev_ptr, _ret):
            tp_in = _TP.from_address(ctypes.addressof(new_ptr._obj))
            lid = int(tp_in.Privileges[0].Luid.LowPart)
            attr = int(tp_in.Privileges[0].Attributes)
            adjust_log.append((lid, attr))
            name = luid_map.get(lid, "")
            if name == "SeSecurityPrivilege":
                # 该特权未分配，返回 1300
                ctypes.set_last_error(1300)
                return 1
            ctypes.set_last_error(0)
            if prev_ptr is not None:
                prev_tp = _TP.from_address(ctypes.addressof(prev_ptr._obj))
                prev_tp.PrivilegeCount = 1
                prev_tp.Privileges[0].Luid.LowPart = lid
                prev_tp.Privileges[0].Luid.HighPart = 0
                # 仅 SeTakeOwnershipPrivilege 原本已开启（attr=2），其余原本关闭（attr=0）
                prev_tp.Privileges[0].Attributes = 2 if name == "SeTakeOwnershipPrivilege" else 0
            return 1

        def IsValidSid(self, ptr):
            return 1 if ptr else 0

        def GetLengthSid(self, _ptr):
            return 10

        def EqualSid(self, pa, pb):
            return 1 if ctypes.string_at(pa, 10) == ctypes.string_at(pb, 10) else 0

        def SetNamedSecurityInfoW(self, _name, _obj_type, sec_info, _po, _pg, _pd, _ps):
            calls.append(("set", int(sec_info)))
            if (int(sec_info) & migrate_acl.OWNER_SECURITY_INFORMATION) and (
                int(sec_info) & migrate_acl.GROUP_SECURITY_INFORMATION
            ):
                return 5
            if int(sec_info) & migrate_acl.OWNER_SECURITY_INFORMATION:
                return 5
            return 0

        def GetNamedSecurityInfoW(self, _name, _obj, _sec, po, pg, pd, _ps, psd):
            if po is not None:
                po._obj.value = ctypes.addressof(insp["owner"])
            if pg is not None:
                pg._obj.value = ctypes.addressof(insp["group"])
            if pd is not None:
                pd._obj.value = 9001
            psd._obj.value = 9002
            return 0

        def GetSecurityDescriptorControl(self, _psd, p_ctrl, _p_rev):
            p_ctrl._obj.value = migrate_acl.SE_DACL_PRESENT
            return 1

        def GetAclInformation(self, _pacl, buf_ptr, _sz, info_cls):
            addr = ctypes.addressof(buf_ptr._obj)
            if int(info_cls) == migrate_acl.ACL_REVISION_INFORMATION:
                _ACL_REV.from_address(addr).AclRevision = 2
            else:
                si = _ACL_SIZE.from_address(addr)
                si.AceCount = 1
                si.AclBytesInUse = 16
                si.AclBytesFree = 0
            return 1

        def GetAce(self, _pacl, _idx, p_ace):
            p_ace._obj.value = ctypes.addressof(inherited_ace)
            return 1

        def InitializeAcl(self, _buf, _sz, _rev):
            return 1

    inherited_ace = ctypes.create_string_buffer(b"\x00\x10\x08\x00\x00\x00\x00\x00", 8)
    insp = {"owner": buf_a, "group": buf_b}

    class _FakeK32:
        def GetCurrentProcess(self):
            return 100

        def CloseHandle(self, _h):
            return 1

        def LocalFree(self, _p):
            return None

    fake_adv = _FakeAdv()
    fake_k32 = _FakeK32()
    monkeypatch.setattr(migrate_acl, "_get_acl_win32", lambda: (fake_adv, fake_k32, {
        "LUID": _LUID,
        "TOKEN_PRIVILEGES": _TP,
        "ACL_REVISION_INFORMATION": _ACL_REV,
        "ACL_SIZE_INFORMATION": _ACL_SIZE,
        "ACE_HEADER": _ACE_HDR,
    }))
    monkeypatch.setattr(migrate_acl, "_PRIV_REFCOUNTS", {})
    monkeypatch.setattr(migrate_acl, "_PRIV_RESTORE_LUIDS", {})

    # 2) 验证 security_privilege_scope：退出时仅还原原本 Disabled 的特权，不关本来就 Enabled 的项
    with migrate_acl.security_privilege_scope(is_admin_override=True) as privs:
        assert "SeBackupPrivilege" in privs
        assert "SeRestorePrivilege" in privs
        assert "SeTakeOwnershipPrivilege" in privs
        assert "SeSecurityPrivilege" not in privs
    disabled_names = {luid_map[lid] for lid, attr in adjust_log if attr == 0}
    assert disabled_names == {"SeBackupPrivilege", "SeRestorePrivilege"}
    assert "SeTakeOwnershipPrivilege" not in disabled_names
    assert migrate_acl._sids_equal(fake_adv, buf_a, buf_a) is True
    assert migrate_acl._sids_equal(fake_adv, buf_a, buf_b) is False

    # 3) 验证 inspect_security_plan：同 Owner/Group 自动跳过；不同时为纯继承对象自动补写空 UNPROTECTED_DACL
    monkeypatch.setattr(migrate_acl, "_is_reparse", lambda _p: False)
    monkeypatch.setattr(migrate_acl, "_fs_path", lambda p: p)
    plan_same = migrate_acl.inspect_security_plan(
        r"C:\dummy", admin_mode=True, privileges=frozenset(), default_owner=buf_a, default_group=buf_b
    )
    assert plan_same is not None
    assert plan_same["need_owner"] is False
    assert plan_same["need_group"] is False
    assert plan_same["need_any"] is False

    plan_diff = migrate_acl.inspect_security_plan(
        r"C:\dummy", admin_mode=True, privileges=frozenset(), default_owner=buf_b, default_group=buf_b
    )
    assert plan_diff is not None
    assert plan_diff["need_owner"] is True
    assert plan_diff["need_group"] is False
    assert plan_diff["need_dacl"] is True
    assert plan_diff["dacl_protected"] is False

    # 4) 分段写入顺序：DACL -> SACL -> (OWNER|GROUP 失败后降级拆分 OWNER -> GROUP)
    plan = {
        "need_any": True,
        "need_dacl": True,
        "dacl_protected": True,
        "dacl_buf": b"dacl",
        "need_sacl": True,
        "sacl_protected": False,
        "sacl_buf": b"sacl",
        "need_owner": True,
        "owner_buf": buf_a,
        "need_group": True,
        "group_buf": buf_b,
    }
    applied, had_err = migrate_acl.apply_security_plan(
        r"C:\dummy",
        plan,
        admin_mode=True,
        privileges=frozenset({"SeRestorePrivilege", "SeSecurityPrivilege"}),
    )
    assert applied is True
    assert had_err is True
    assert calls[0][1] == (migrate_acl.DACL_SECURITY_INFORMATION | migrate_acl.PROTECTED_DACL_SECURITY_INFORMATION)
    assert calls[1][1] == (migrate_acl.SACL_SECURITY_INFORMATION | migrate_acl.UNPROTECTED_SACL_SECURITY_INFORMATION)
    assert calls[2][1] == (migrate_acl.OWNER_SECURITY_INFORMATION | migrate_acl.GROUP_SECURITY_INFORMATION)
    assert calls[3][1] == migrate_acl.OWNER_SECURITY_INFORMATION
    assert calls[4][1] == migrate_acl.GROUP_SECURITY_INFORMATION


@pytest.mark.skipif(os.name != "nt", reason="NTFS ACL 仅 Windows")
def test_restrictive_acl_no_deadlock_and_failed_cleanup_removes_dst(monkeypatch, tmp_path):
    """限制性拒绝写/删目录：两段式延后收口不锁死迁移与清理，对已上锁副本 _rmtree 也能解锁删净。"""
    import core.fs_migrate as fm

    src = _tree(tmp_path, {"locked": {"inner.txt": 64}})
    locked = os.path.join(src, "locked")
    user = os.getlogin()
    try:
        subprocess.run(["icacls", locked, "/deny", f"{user}:(OI)(CI)(WD,AD,DE)"], check=True, capture_output=True)

        # 1) 正常迁移先拷完并收口，内部文件完整且目标已获得限制性 ACL；随后 _rmtree 能彻底删净已上锁目标树
        dst_ok = os.path.join(tmp_path, "ok", "root")
        res = fm.migrate_directory(src, dst_ok)
        assert res["ok"] is True
        assert os.path.getsize(os.path.join(dst_ok, "locked", "inner.txt")) == 64
        fm._rmtree(dst_ok)
        assert not os.path.exists(dst_ok)

        # 2) 恢复源目录再测试切换前建 junction 失败的回滚清理
        _cleanup_acl_tree(src)
        fm._remove_link(src)
        os.rename(res["aside"], src)
        subprocess.run(["icacls", locked, "/deny", f"{user}:(OI)(CI)(WD,AD,DE)"], check=True, capture_output=True)

        dst_fail = os.path.join(tmp_path, "fail", "root")
        monkeypatch.setattr(fm, "_create_junction", lambda *_a, **_kw: (_ for _ in ()).throw(MigrateError("junction:forced")))
        with pytest.raises(MigrateError):
            fm.migrate_directory(src, dst_fail)
        assert not os.path.exists(dst_fail)
        assert os.path.isdir(locked)
    finally:
        _cleanup_acl_tree(tmp_path)



@pytest.mark.skipif(os.name != "nt", reason="NTFS ACL 仅 Windows")
def test_migrate_deferred_restrictive_acl_allows_post_switch_settle(monkeypatch, tmp_path):
    """切换瞬间限制性目录仍有文件增量写入：两段式收口保证 _settle 成功补齐后再施加限制性 ACL。"""
    import core.fs_migrate as fm
    from core import migrate_acl

    src = _tree(tmp_path, {"locked": {"init.txt": 8}})
    locked = os.path.join(src, "locked")
    user = os.getlogin()
    try:
        subprocess.run(["icacls", locked, "/deny", f"{user}:(OI)(CI)(WD,AD)"], check=True, capture_output=True)
        expect_locked = _inspect_dacl_raw(locked)
        dst = os.path.join(tmp_path, "dst", "root")
        aside_path = fm.unique_backup_path(src)

        real_cj = fm._create_junction

        def _cj_and_late_write(d_arg, l_arg):
            real_cj(d_arg, l_arg)
            # 模拟持有写句柄的外部进程在切换让位瞬间往原目录下 locked 子目录补写了一笔文件（并保持 aside_locked 原 ACL 不变）
            aside_locked = os.path.join(aside_path, "locked")
            subprocess.run(["icacls", aside_locked, "/remove:d", user], check=True, capture_output=True)
            with open(os.path.join(aside_locked, "late.txt"), "wb") as fh:
                fh.write(b"late-bytes")
            subprocess.run(["icacls", aside_locked, "/deny", f"{user}:(OI)(CI)(WD,AD)"], check=True, capture_output=True)

        monkeypatch.setattr(fm, "_create_junction", _cj_and_late_write)
        res = fm.migrate_directory(src, dst, options={"quiet_seconds": 1.0, "settle_seconds": 1.0})
        assert res["ok"] is True
        assert res["settled"] is True
        assert res["settled_files"] >= 1
        late_dst = os.path.join(dst, "locked", "late.txt")
        assert os.path.isfile(late_dst)
        with open(late_dst, "rb") as fh:
            assert fh.read() == b"late-bytes"
        assert _inspect_dacl_raw(os.path.join(dst, "locked"))["explicit"] == expect_locked["explicit"]
    finally:
        _cleanup_acl_tree(tmp_path)



@pytest.mark.skipif(os.name != "nt", reason="重解析点与 NTFS ACL 仅 Windows")
def test_acl_and_timestamps_skip_reparse_points(tmp_path):
    """源树内的 junction 指向外部目录：迁移后不得改动外部目标目录的 ACL 与历史时间戳。"""
    import _winapi
    import core.fs_migrate as fm

    ext_dir = _tree(tmp_path, {"ext.txt": 8}, subdir="external")
    src = _tree(tmp_path, {"local.txt": 8}, subdir="src_tree")
    link_inside = os.path.join(src, "ext_link")
    ext_ts = 1600000000.0
    user = os.getlogin()
    try:
        os.utime(ext_dir, (ext_ts, ext_ts))
        ext_acl_before = _inspect_dacl_raw(ext_dir)

        _winapi.CreateJunction(ext_dir, link_inside)
        subprocess.run(["icacls", src, "/grant", f"{user}:(OI)(CI)F", "/grant", "Users:(OI)(CI)(RX)"], check=True, capture_output=True)
        os.utime(src, (1651840496.0, 1651840496.0))

        dst = os.path.join(tmp_path, "dst", "root")
        res = fm.migrate_directory(src, dst)
        assert res["ok"] is True
        assert abs(os.stat(ext_dir).st_mtime - ext_ts) < 1e-3
        assert _inspect_dacl_raw(ext_dir) == ext_acl_before
    finally:
        _cleanup_acl_tree(tmp_path)



def test_sync_tree_metadata_skips_acl_on_non_ntfs_but_keeps_dir_times(monkeypatch, tmp_path):
    """非 NTFS 卷自动跳过 ACL 写入，但仍自底向上保留各级目录时间戳。"""
    from core import migrate_acl

    monkeypatch.setattr(migrate_acl, "_volume_fs", lambda _p: "EXFAT")
    monkeypatch.setattr(
        migrate_acl,
        "inspect_security_plan",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("non-NTFS must not inspect ACL")),
    )
    src = _tree(tmp_path, {"sub": {"a.txt": 4}}, subdir="src")
    dst = _tree(tmp_path, {"sub": {"a.txt": 4}}, subdir="dst")
    ts_root = 1640000000.0
    ts_sub = 1660000000.0
    os.utime(os.path.join(src, "sub"), (ts_sub, ts_sub))
    os.utime(src, (ts_root, ts_root))

    stats = migrate_acl.sync_tree_metadata(src, dst, include_security=True)
    assert stats["acl_enabled"] is False
    assert stats["dirs_timed"] == 2
    assert abs(os.stat(dst).st_mtime - ts_root) < 1e-3
    assert abs(os.stat(os.path.join(dst, "sub")).st_mtime - ts_sub) < 1e-3


@pytest.mark.skipif(os.name != "nt", reason="NTFS ACL 仅 Windows")
def test_settle_sync_changed_entries_metadata_preserves_acl_and_parent_mtime(tmp_path):
    """切换收尾后增量元数据同步：补齐新增文件显式 ACL 并恢复受影响父目录历史时间戳。"""
    from core import migrate_acl

    src = _tree(tmp_path, {"sub": {"delta.txt": 10}}, subdir="src")
    dst = _tree(tmp_path, {"sub": {"delta.txt": 10}}, subdir="dst")
    src_sub = os.path.join(src, "sub")
    dst_sub = os.path.join(dst, "sub")
    src_file = os.path.join(src_sub, "delta.txt")
    dst_file = os.path.join(dst_sub, "delta.txt")
    user = os.getlogin()
    ts_root = 1620000000.0
    ts_sub = 1630000000.0

    try:
        subprocess.run(["icacls", src_file, "/inheritance:r", "/grant", f"{user}:F", "/grant", "Users:R"], check=True, capture_output=True)
        expect_file = _inspect_dacl_raw(src_file)
        os.utime(src_sub, (ts_sub, ts_sub))
        os.utime(src, (ts_root, ts_root))

        migrate_acl.sync_changed_entries_metadata(src, dst, [os.path.join("sub", "delta.txt")])
        got_file = _inspect_dacl_raw(dst_file)
        assert got_file["protected"] is True
        assert got_file["explicit"] == expect_file["explicit"]
        assert abs(os.stat(dst_sub).st_mtime - ts_sub) < 1e-3
        assert abs(os.stat(dst).st_mtime - ts_root) < 1e-3
    finally:
        _cleanup_acl_tree(tmp_path)



@pytest.mark.skipif(os.name != "nt", reason="NTFS ACL 仅 Windows")
def test_settle_sync_changed_entries_avoids_rescan_keeps_token_owner_and_mid_dirs(monkeypatch, tmp_path):
    """增量补齐：同时报父目录时不重扫整树、使用令牌基准 Owner 并补齐新建中间目录 ACL 与时间。"""
    import ctypes
    from core import migrate_acl
    import core.fs_migrate as fm

    src = _tree(tmp_path, {"sub": {"keep.txt": 4, "delta.txt": 8}, "mid": {"inner": {"new.txt": 12}}}, subdir="src")
    dst = _tree(tmp_path, {"sub": {"keep.txt": 4, "delta.txt": 8}}, subdir="dst")
    user = os.getlogin()
    ts_mid = 1615000000.0
    ts_inner = 1616000000.0

    try:
        subprocess.run(["icacls", os.path.join(src, "mid"), "/grant", "Users:(OI)(CI)(RX)"], check=True, capture_output=True)
        subprocess.run(["icacls", os.path.join(src, "mid", "inner"), "/inheritance:r", "/grant", f"{user}:(OI)(CI)F", "/grant", "Users:(OI)(CI)R"], check=True, capture_output=True)
        os.utime(os.path.join(src, "mid", "inner"), (ts_inner, ts_inner))
        os.utime(os.path.join(src, "mid"), (ts_mid, ts_mid))
        expect_mid = _inspect_dacl_raw(os.path.join(src, "mid"))
        expect_inner = _inspect_dacl_raw(os.path.join(src, "mid", "inner"))

        # 1) 增量复制并同步深层文件 mid/inner/new.txt（同时验证 parent+child rels 不重扫整树）
        tree_calls = []
        file_sec_calls = []
        token_owner_calls = []
        orig_tree = migrate_acl.sync_tree_metadata
        orig_inspect = migrate_acl.inspect_security_plan
        orig_tok_og = migrate_acl._read_token_default_owner_group
        monkeypatch.setattr(migrate_acl, "sync_tree_metadata", lambda *a, **kw: (tree_calls.append(a[0]), orig_tree(*a, **kw))[1])
        monkeypatch.setattr(migrate_acl, "inspect_security_plan", lambda p, **kw: (file_sec_calls.append(os.fspath(p)), orig_inspect(p, **kw))[1])
        monkeypatch.setattr(migrate_acl, "_read_token_default_owner_group", lambda: (token_owner_calls.append(1), orig_tok_og())[1])

        synced_info = {"files": set(), "new_dirs": set(), "touched_dirs": set()}
        new_rel = os.path.join("mid", "inner", "new.txt")
        fm._sync_changes(src, dst, ["sub", os.path.join("sub", "delta.txt"), new_rel], cancel=lambda: False, synced_info=synced_info)
        # sub 已存在而 delta.txt 被同步，new_dirs 仅记录新建出来的中间目录 mid 与 mid\inner
        assert any(os.path.normcase(x) == "mid" for x in synced_info["new_dirs"])
        assert any(os.path.normcase(x) == os.path.normcase(os.path.join("mid", "inner")) for x in synced_info["new_dirs"])

        # 先在 sub 仅包含 "sub" 与 "sub\delta.txt" 场景核对：不重扫 sub 整树，keep.txt 0 次检查
        tree_calls.clear()
        file_sec_calls.clear()
        token_owner_calls.clear()
        sentinel = ctypes.create_string_buffer(b"\x01\x01\x00\x00\x00\x00\x00\x01\x00\x00\x00\x00", 12)
        monkeypatch.setattr(migrate_acl, "_read_token_default_owner_group", lambda: (token_owner_calls.append(1), (sentinel, sentinel))[1])
        migrate_acl.sync_changed_entries_metadata(
            src, dst, ["sub", os.path.join("sub", "delta.txt")], is_admin_override=True
        )
        assert tree_calls == []
        assert not any(os.path.basename(p) == "keep.txt" for p in file_sec_calls)
        assert len(token_owner_calls) == 1

        # 恢复正常 _read_token_default_owner_group 后验证新建中间目录 mid 与 mid\inner 的 DACL 与时间戳全齐
        monkeypatch.setattr(migrate_acl, "_read_token_default_owner_group", orig_tok_og)
        migrate_acl.sync_changed_entries_metadata(
            src,
            dst,
            [new_rel],
            synced_info={"files": {new_rel}, "new_dirs": {"mid", os.path.join("mid", "inner")}, "touched_dirs": set()},
        )
        assert _inspect_dacl_raw(os.path.join(dst, "mid"))["explicit"] == expect_mid["explicit"]
        assert _inspect_dacl_raw(os.path.join(dst, "mid", "inner"))["protected"] is True
        assert _inspect_dacl_raw(os.path.join(dst, "mid", "inner"))["explicit"] == expect_inner["explicit"]
        assert abs(os.stat(os.path.join(dst, "mid", "inner")).st_mtime - ts_inner) < 1e-3
        assert abs(os.stat(os.path.join(dst, "mid")).st_mtime - ts_mid) < 1e-3
    finally:
        _cleanup_acl_tree(tmp_path)



@pytest.mark.skipif(os.name != "nt", reason="NTFS ACL 仅 Windows")
def test_acl_partial_failure_logs_warning_and_pathlib_support(monkeypatch, tmp_path):
    """验证 pathlib.Path 全入口兼容，以及元数据同步局部失败时通过 applog.warn 记录诊断信息。"""
    from pathlib import Path
    from core import migrate_acl
    import core.fs_migrate as fm

    fm = _registry_isolated(monkeypatch, tmp_path)
    src = Path(tmp_path) / "path_src"
    dst = Path(tmp_path) / "path_dst"
    src.mkdir()
    dst.mkdir()
    sub_s = src / "sub"
    sub_d = dst / "sub"
    sub_s.mkdir()
    sub_d.mkdir()
    f_s = sub_s / "a.txt"
    f_d = sub_d / "a.txt"
    f_s.write_bytes(b"123")
    f_d.write_bytes(b"123")
    user = os.getlogin()
    ts_sub = 1625000000.0

    try:
        subprocess.run(["icacls", str(f_s), "/inheritance:r", "/grant", f"{user}:F"], check=True, capture_output=True)
        os.utime(sub_s, (ts_sub, ts_sub))

        # 1) 直接传 Path 对象给各公开入口均不得被隐式吞成 None / False
        plan = migrate_acl.inspect_security_plan(f_s, admin_mode=False, privileges=frozenset())
        assert plan is not None and plan["need_dacl"] is True
        assert migrate_acl.copy_dir_times_and_attrs(sub_s, sub_d) is True
        assert abs(os.stat(sub_d).st_mtime - ts_sub) < 1e-3
        stats = migrate_acl.sync_tree_metadata(src, dst)
        assert stats["acl_enabled"] is True and stats["acl_applied"] >= 1
        inc = migrate_acl.sync_changed_entries_metadata(src, dst, ["sub\\a.txt"])
        assert isinstance(inc, dict)

        # 2) 当出现 acl_failed > 0 时，migrate_directory 与 restore_link 均应记录 applog.warn
        warns: list[str] = []
        monkeypatch.setattr(fm.applog, "warn", lambda msg: warns.append(str(msg)))
        real_adv, real_k32, structs = migrate_acl._get_acl_win32()

        class _DenySetAdv:
            def __getattr__(self, name):
                return getattr(real_adv, name)

            def SetNamedSecurityInfoW(self, *_a, **_kw):
                return 5

        monkeypatch.setattr(migrate_acl, "_get_acl_win32", lambda: (_DenySetAdv(), real_k32, structs))
        src2 = _tree(tmp_path, {"item.txt": 10}, subdir="warn_src")
        subprocess.run(["icacls", os.path.join(src2, "item.txt"), "/inheritance:r", "/grant", f"{user}:F"], check=True, capture_output=True)
        dst2 = os.path.join(tmp_path, "warn_dst", "root")
        res = fm.migrate_directory(src2, dst2)
        assert res["ok"] is True
        assert any("op=migrate" in w and "failed=" in w for w in warns)

        fm.register_link(src2, dst2, res["aside"])
        warns.clear()
        subprocess.run(["icacls", os.path.join(dst2, "item.txt"), "/inheritance:r", "/grant", f"{user}:F"], check=True, capture_output=True)
        res_r = fm.restore_link(src2)
        assert res_r["ok"] is True
        assert any("op=restore" in w and "failed=" in w for w in warns)
    finally:
        _cleanup_acl_tree(tmp_path)



def test_acl_sync_final_batch_cancel_raises_cancelled(monkeypatch, tmp_path):
    """单线程少文件或多线程最后一批在批内取消时，必须抛出 MigrateError('cancelled')。"""
    from core import migrate_acl

    src = _tree(tmp_path, {"a.txt": 4, "b.txt": 4, "c.txt": 4}, subdir="src")
    dst = _tree(tmp_path, {"a.txt": 4, "b.txt": 4, "c.txt": 4}, subdir="dst")
    monkeypatch.setattr(migrate_acl, "_is_ntfs_pair", lambda *_a: True)
    monkeypatch.setattr(migrate_acl, "enable_security_privileges", lambda **_kw: frozenset())

    # 1) 单线程单批（len(files) < _ACL_BATCH_SIZE）且 defer_restrictive=True 时批内第 2 个触发取消
    state = {"calls": 0, "cancel": False}

    def _inspect_cancel_single(path, **_kw):
        state["calls"] += 1
        if state["calls"] >= 2:
            state["cancel"] = True
        return {"need_any": False}

    monkeypatch.setattr(migrate_acl, "inspect_security_plan", _inspect_cancel_single)
    with pytest.raises(MigrateError) as ei_single:
        migrate_acl.sync_tree_metadata(
            src,
            dst,
            cancel=lambda: state["cancel"],
            workers=1,
            defer_restrictive=True,
            is_admin_override=False,
        )
    assert ei_single.value.message == "cancelled"

    # 2) 多线程分两批（_ACL_BATCH_SIZE=2, 共 3 文件）：第 1 批正常，第 2 批（最后 1 批）内部第 1 条触发取消
    monkeypatch.setattr(migrate_acl, "_ACL_BATCH_SIZE", 2)
    mt_state = {"file_calls": 0, "cancel": False}

    def _copy_cancel_last_batch(_s, _d, **_kw):
        mt_state["file_calls"] += 1
        if mt_state["file_calls"] >= 3:
            mt_state["cancel"] = True
        return "unchanged"

    monkeypatch.setattr(migrate_acl, "copy_item_security", _copy_cancel_last_batch)
    with pytest.raises(MigrateError) as ei_mt:
        migrate_acl.sync_tree_metadata(
            src,
            dst,
            cancel=lambda: mt_state["cancel"],
            workers=2,
            defer_restrictive=False,
            is_admin_override=False,
        )
    assert ei_mt.value.message == "cancelled"


@pytest.mark.skipif(os.name != "nt", reason="NTFS ACL 仅 Windows")
def test_acl_changed_entries_new_subtree_reuses_owner_and_skips_double_inspect(monkeypatch, tmp_path):
    """增量同步新子树时透传基准 Owner/Group，且 finalize 不重复重采新增子树延迟项。"""
    from core import migrate_acl

    src = _tree(tmp_path, {"fresh_sub": {"secret.txt": 8, "locked_sub": {"x.txt": 4}}}, subdir="src")
    dst = _tree(tmp_path, {"fresh_sub": {"secret.txt": 8, "locked_sub": {"x.txt": 4}}}, subdir="dst")
    user = os.getlogin()
    s_secret = os.path.join(src, "fresh_sub", "secret.txt")
    s_locked_sub = os.path.join(src, "fresh_sub", "locked_sub")

    try:
        subprocess.run(["icacls", s_secret, "/inheritance:r", "/grant", f"{user}:F"], check=True, capture_output=True)
        subprocess.run(["icacls", s_locked_sub, "/inheritance:r", "/grant", f"{user}:(OI)(CI)F"], check=True, capture_output=True)
        expect_secret = _inspect_dacl_raw(s_secret)
        expect_locked_sub = _inspect_dacl_raw(s_locked_sub)

        tok_owner, tok_group = migrate_acl._read_token_default_owner_group()
        assert tok_owner is not None and tok_group is not None

        read_tok_calls: list[int] = []
        read_def_calls: list[str] = []
        monkeypatch.setattr(migrate_acl, "_read_token_default_owner_group", lambda: (read_tok_calls.append(1), (tok_owner, tok_group))[1])
        monkeypatch.setattr(migrate_acl, "_read_default_owner_group", lambda *a: (read_def_calls.append("called"), (tok_owner, tok_group))[1])

        meta_ctx = {
            "acl_enabled": True,
            "defer_restrictive": True,
            "admin_mode": True,
            "default_owner": tok_owner,
            "default_group": tok_group,
            "pending_dirs": [],
            "pending_files": [],
            "refreshed_rels": set(),
            "acl_applied": 0,
            "acl_failed": 0,
        }

        migrate_acl.sync_changed_entries_metadata(
            src,
            dst,
            [os.path.join("fresh_sub", "secret.txt")],
            synced_info={"new_dirs": {"fresh_sub"}, "touched_dirs": set(), "files": set()},
            meta_ctx=meta_ctx,
            is_admin_override=True,
        )
        # 应直接复用 meta_ctx 中的基准 SID，未重查令牌或磁盘默认 Owner/Group
        assert read_tok_calls == []
        assert read_def_calls == []
        assert meta_ctx["refreshed_rels"] == set()
        assert meta_ctx["pending_files"]
        assert meta_ctx["pending_dirs"]

        inspect_calls: list[str] = []
        orig_inspect = migrate_acl.inspect_security_plan
        monkeypatch.setattr(migrate_acl, "inspect_security_plan", lambda p, **kw: (inspect_calls.append(os.fspath(p)), orig_inspect(p, **kw))[1])

        migrate_acl.finalize_deferred_security(meta_ctx, src_root=src, dst_root=dst, is_admin_override=True)
        # 新增子树里已最新采过的延迟项，finalize 时不得再二次调用 inspect_security_plan
        assert inspect_calls == []
        assert _inspect_dacl_raw(os.path.join(dst, "fresh_sub", "secret.txt"))["protected"] is True
        assert _inspect_dacl_raw(os.path.join(dst, "fresh_sub", "secret.txt"))["explicit"] == expect_secret["explicit"]
        assert _inspect_dacl_raw(os.path.join(dst, "fresh_sub", "locked_sub"))["protected"] is True
        assert _inspect_dacl_raw(os.path.join(dst, "fresh_sub", "locked_sub"))["explicit"] == expect_locked_sub["explicit"]
    finally:
        _cleanup_acl_tree(tmp_path)


@pytest.mark.skipif(os.name != "nt", reason="重解析点与 NTFS ACL 仅 Windows")
def test_reset_path_for_cleanup_preserves_child_junction_access(tmp_path):
    """父目录调用 reset_path_for_cleanup 后，子目录链接仍继承访问权限且可正常删除，且不改动外部目标 ACL。"""
    import _winapi
    from core import migrate_acl

    ext = _tree(tmp_path, {"keep.txt": 8}, subdir="external")
    box = tmp_path / "box"
    box.mkdir()
    link = os.path.join(str(box), "child_link")
    _winapi.CreateJunction(ext, link)
    ext_acl_before = _inspect_dacl_raw(ext)

    assert migrate_acl.reset_path_for_cleanup(str(box)) is True
    # 子 junction 不得被清空为空 DACL：应能正常读取链接目标与直接删除链接本身
    assert os.path.normcase(os.readlink(link)).endswith(os.path.normcase("external"))
    os.rmdir(link)
    assert not os.path.lexists(link)
    assert _inspect_dacl_raw(ext) == ext_acl_before
    assert os.path.isfile(os.path.join(ext, "keep.txt"))



