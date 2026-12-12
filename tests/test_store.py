"""快照存储管理与应用设置测试。"""

import os

import pytest

from core.models import Entry, SnapshotMeta
from core.snapshot import write_snapshot
from core import store
from core.snapshot import SnapshotError
from core.store import (
    apply_settings,
    builtin_snapshot_dir,
    create_snapshot_folder,
    default_scan_workers,
    default_snapshot_dir,
    delete_snapshot,
    delete_snapshot_folder,
    get_compress_snapshots,
    get_lang,
    get_log_level,
    get_log_sanitize,
    get_scan_workers,
    get_snapshot_dir_configured,
    get_theme,
    get_use_mft,
    get_search_memory_index,
    get_temp_cleanup,
    is_log_level_explicit,
    is_log_sanitize_explicit,
    list_snapshot_folders,
    list_snapshots,
    move_snapshot_to_folder,
    new_snapshot_path,
    rename_snapshot_folder,
    reset_settings_to_defaults,
    sanitize_folder_name,
    set_compress_snapshots,
    set_lang,
    set_log_level,
    set_log_sanitize,
    set_note,
    set_pinned_snapshots,
    set_scan_workers,
    set_snapshot_dir,
    set_snapshot_order,
    set_snapshot_sort,
    set_theme,
    set_use_mft,
    set_search_memory_index,
    set_temp_cleanup,
    settings_path,
    snapshot_content_key,
    snapshot_info,
    _apply_loaded,
    _load_settings_yaml,
    _write_settings_yaml,
)


@pytest.fixture(autouse=True)
def _isolate_settings(tmp_path, monkeypatch):
    """所有用例把应用数据根指到 tmp，避免读写真实 settings.yaml。"""
    monkeypatch.setattr(store, "_app_base_dir", lambda: str(tmp_path))
    store._data_wiped = False
    store._settings_wsmc_version = ""
    store._use_mft = True
    store._compress_snapshots = True
    store._search_memory_index = True
    store._temp_cleanup = True
    store._log_sanitize = True
    store._log_sanitize_explicit = None
    store._log_level = "INFO"
    store._log_level_explicit = None
    store._scan_workers = store.default_scan_workers()
    store._lang = "en"
    store._theme = "light"
    store._snapshot_dir = ""
    store._delete_blacklist = []
    store._pinned_snapshots = []
    store._snapshot_order = []
    store._snapshot_sort = "time-desc"
    yield


def _write(db, root, total, when):
    entries = [Entry(id=1, parent_id=None, name="", size=total, is_dir=True)]
    meta = SnapshotMeta(root=root, scanned_at=when, total_size=total)
    write_snapshot(db, root, entries, meta)


def test_new_snapshot_path_naming(tmp_path):
    p = new_snapshot_path("C:\\", when=0.0, out_dir=str(tmp_path))
    assert os.path.basename(p).startswith("C_")
    assert p.endswith(".db")

    p2 = new_snapshot_path("D:\\Games\\Steam", when=0.0, out_dir=str(tmp_path))
    assert "D_Games_Steam" in os.path.basename(p2)


def test_list_snapshots_sorted_newest_first(tmp_path):
    _write(os.path.join(tmp_path, "a.db"), "C:\\", 100, when=10.0)
    _write(os.path.join(tmp_path, "b.db"), "C:\\", 200, when=50.0)
    _write(os.path.join(tmp_path, "c.db"), "C:\\", 300, when=30.0)

    infos = list_snapshots(str(tmp_path))
    assert [i.total_size for i in infos] == [200, 300, 100]  # 按 scanned_at 降序


def test_list_snapshots_skips_bad_files(tmp_path):
    _write(os.path.join(tmp_path, "ok.db"), "C:\\", 100, when=1.0)
    with open(os.path.join(tmp_path, "broken.db"), "wb") as f:
        f.write(b"garbage")
    with open(os.path.join(tmp_path, "ignore.txt"), "w") as f:
        f.write("not a db")

    infos = list_snapshots(str(tmp_path))
    assert len(infos) == 1
    assert infos[0].total_size == 100


def test_delete_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "core.snapshots_store.default_snapshot_dir", lambda: str(tmp_path)
    )
    db = os.path.join(tmp_path, "x.db")
    _write(db, "C:\\", 100, when=1.0)
    assert os.path.exists(db)
    delete_snapshot(db, permanent=True)
    assert not os.path.exists(db)
    delete_snapshot(db, permanent=True)  # 再删不存在的不报错


def test_delete_snapshot_recycle_calls_recycle(tmp_path, monkeypatch):
    """默认 permanent=False 应走回收站，不直接永久删。"""
    monkeypatch.setattr(
        "core.snapshots_store.default_snapshot_dir", lambda: str(tmp_path)
    )
    db = os.path.join(tmp_path, "y.db")
    _write(db, "C:\\", 100, when=1.0)
    calls: list[tuple[str, bool]] = []

    def _fake_delete_guarded(
        abs_path: str, *, permanent: bool = False, **_kw
    ) -> None:
        calls.append((abs_path, permanent))
        os.remove(abs_path)

    monkeypatch.setattr("core.fs_delete.delete_guarded", _fake_delete_guarded)
    delete_snapshot(db)
    assert not os.path.exists(db)
    assert len(calls) == 1
    assert calls[0][1] is False


def test_sanitize_folder_name():
    assert sanitize_folder_name("") == ""
    assert sanitize_folder_name("  工作  ") == "工作"
    with pytest.raises(ValueError):
        sanitize_folder_name("a/b")
    with pytest.raises(ValueError):
        sanitize_folder_name("..")
    with pytest.raises(ValueError):
        sanitize_folder_name("a:b")


def test_list_snapshots_includes_one_level_folder(tmp_path):
    _write(os.path.join(tmp_path, "root.db"), "C:\\", 10, when=1.0)
    sub = tmp_path / "归档"
    sub.mkdir()
    _write(str(sub / "in_folder.db"), "D:\\", 20, when=2.0)
    deeper = sub / "nested"
    deeper.mkdir()
    _write(str(deeper / "too_deep.db"), "E:\\", 30, when=3.0)

    infos = list_snapshots(str(tmp_path))
    paths = {os.path.basename(i.path): i for i in infos}
    assert set(paths) == {"root.db", "in_folder.db"}
    assert paths["root.db"].folder == ""
    assert paths["in_folder.db"].folder == "归档"
    assert "folder" in paths["in_folder.db"].to_dict()


def test_create_move_rename_delete_folder(tmp_path):
    db = os.path.join(tmp_path, "x.db")
    _write(db, "C:\\", 100, when=1.0)

    name = create_snapshot_folder("Games", out_dir=str(tmp_path))
    assert name == "Games"
    assert "Games" in list_snapshot_folders(str(tmp_path))

    new_path = move_snapshot_to_folder(db, "Games", out_dir=str(tmp_path))
    assert os.path.isfile(new_path)
    assert os.path.basename(os.path.dirname(new_path)) == "Games"
    info = snapshot_info(new_path, base_dir=str(tmp_path))
    assert info.folder == "Games"

    renamed = rename_snapshot_folder("Games", "游戏", out_dir=str(tmp_path))
    assert renamed == "游戏"
    assert not os.path.isdir(os.path.join(tmp_path, "Games"))
    infos = list_snapshots(str(tmp_path))
    assert len(infos) == 1
    assert infos[0].folder == "游戏"

    # 非空不能删
    with pytest.raises(OSError):
        delete_snapshot_folder("游戏", out_dir=str(tmp_path), force=False)

    back = move_snapshot_to_folder(infos[0].path, "", out_dir=str(tmp_path))
    assert os.path.dirname(back) == str(tmp_path) or os.path.samefile(
        os.path.dirname(back), str(tmp_path)
    )
    # 移空后空夹应被清掉
    assert "游戏" not in list_snapshot_folders(str(tmp_path))

    create_snapshot_folder("空夹", out_dir=str(tmp_path))
    delete_snapshot_folder("空夹", out_dir=str(tmp_path))
    assert "空夹" not in list_snapshot_folders(str(tmp_path))


def test_snapshot_info_reads_external_path(tmp_path):
    """用户把快照挪到别处后，仍可按绝对路径读摘要。"""
    other = tmp_path / "elsewhere"
    other.mkdir()
    db = other / "moved.db"
    _write(str(db), "D:\\Games", 4096, when=42.0)
    info = snapshot_info(str(db))
    assert info.root == "D:\\Games"
    assert info.total_size == 4096
    assert info.scanned_at == 42.0
    assert info.path == os.path.abspath(str(db))


def test_snapshot_info_rejects_non_snapshot(tmp_path):
    bad = tmp_path / "note.txt"
    bad.write_text("nope", encoding="utf-8")
    with pytest.raises(SnapshotError):
        snapshot_info(str(bad))


def test_snapshot_content_key_stable_across_paths(tmp_path):
    """复制到另一路径后 content_key 相同（导入去重依据）。"""
    a = tmp_path / "a.db"
    bdir = tmp_path / "other"
    bdir.mkdir()
    b = bdir / "b.db"
    _write(str(a), "C:\\", 1000, when=12.5)
    _write(str(b), "C:\\", 1000, when=12.5)
    ia, ib = snapshot_info(str(a),), snapshot_info(str(b))
    assert ia.content_key == ib.content_key
    assert ia.content_key == snapshot_content_key("C:\\", 12.5, 1000, 0, 0)
    assert "content_key" in ia.to_dict()

    # 不同扫描时间 → 不同指纹
    c = tmp_path / "c.db"
    _write(str(c), "C:\\", 1000, when=99.0)
    assert snapshot_info(str(c)).content_key != ia.content_key


def test_snapshot_note_in_file(tmp_path):
    """备注写入快照文件本身；复制文件后新路径也带备注。"""
    import shutil

    a = tmp_path / "a.db"
    b = tmp_path / "copy.db"
    _write(str(a), "E:\\Data", 500, when=7.0)
    assert set_note(str(a), "  weekly backup  ") == "weekly backup"
    assert snapshot_info(str(a)).note == "weekly backup"
    assert snapshot_info(str(a)).to_dict()["note"] == "weekly backup"
    shutil.copy2(str(a), str(b))
    assert snapshot_info(str(b)).note == "weekly backup"
    assert set_note(str(a), "") == ""
    assert snapshot_info(str(a)).note == ""
    # 清除 a 不影响已复制的 b
    assert snapshot_info(str(b)).note == "weekly backup"


def test_scan_workers_default_is_positive_and_clamped():
    """默认线程数：HDD→1，SSD/未知→CPU 核数。"""
    d = default_scan_workers()
    assert d >= 1
    assert d <= max(1, os.cpu_count() or 1)
    assert isinstance(d, int)


def test_set_and_get_scan_workers_roundtrip():
    assert set_scan_workers(4) == 4
    assert get_scan_workers() == 4


def test_set_scan_workers_clamps_out_of_range():
    assert set_scan_workers(0) == 1
    assert set_scan_workers(999) == 128


def test_dev_tools_setting_roundtrip():
    """开发者工具开关：默认关，应用后内存与写盘、重载都要一致。"""
    from core.store import get_dev_tools

    assert get_dev_tools() is False
    assert apply_settings({"dev_tools": True}).get("dev_tools") is True
    assert get_dev_tools() is True
    assert "dev_tools: true" in open(store.settings_path(), encoding="utf-8").read()
    store._apply_loaded(store._load_settings_yaml(store.settings_path()))
    assert get_dev_tools() is True
    apply_settings({"dev_tools": False})
    assert get_dev_tools() is False


def test_legacy_update_badge_ignored_silently():
    """旧配置文件残留 update_badge 时应静默忽略，且保存后不再写回该键。"""
    apply_settings({"auto_check_updates": True})
    path = store.settings_path()
    with open(path, "r", encoding="utf-8") as fh:
        text = fh.read()
    text = text.replace(
        "  auto_check_updates: true",
        "  auto_check_updates: true\n  update_badge: false",
    )
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    store._apply_loaded(store._load_settings_yaml(path))
    res = apply_settings({"update_badge": False, "auto_check_updates": True})
    assert "update_badge" not in res
    assert "update_badge" not in open(path, encoding="utf-8").read()


def test_perf_prompt_setting_roundtrip():
    """性能测试提示开关：默认开，勾过不再提醒后写盘与重载都要保持关。"""
    from core.store import get_perf_prompt

    assert get_perf_prompt() is True
    assert apply_settings({"perf_prompt": False}).get("perf_prompt") is False
    assert get_perf_prompt() is False
    assert "perf_prompt: false" in open(store.settings_path(), encoding="utf-8").read()
    store._apply_loaded(store._load_settings_yaml(store.settings_path()))
    assert get_perf_prompt() is False
    apply_settings({"perf_prompt": True})
    assert get_perf_prompt() is True


def test_compress_snapshots_defaults_on():
    set_compress_snapshots(True)
    assert get_compress_snapshots() is True
    assert set_compress_snapshots(False) is False
    assert get_compress_snapshots() is False
    assert set_compress_snapshots(True) is True


def test_use_mft_defaults_on():
    assert get_use_mft() is True
    assert set_use_mft(False) is False
    assert get_use_mft() is False
    set_use_mft(True)


def test_search_memory_index_defaults_on():
    assert get_search_memory_index() is True
    assert set_search_memory_index(False) is False
    assert get_search_memory_index() is False
    assert set_search_memory_index(True) is True


def test_temp_cleanup_defaults_on():
    assert get_temp_cleanup() is True
    assert set_temp_cleanup(False) is False
    assert get_temp_cleanup() is False
    assert set_temp_cleanup(True) is True


def test_log_sanitize_defaults_on_and_explicit_flag():
    assert get_log_sanitize() is True
    assert is_log_sanitize_explicit() is False
    assert set_log_sanitize(False) is False
    assert get_log_sanitize() is False
    assert is_log_sanitize_explicit() is True
    assert set_log_sanitize(True) is True
    assert get_log_sanitize() is True


def test_log_level_defaults_info_and_explicit_flag():
    assert get_log_level() == "INFO"
    assert is_log_level_explicit() is False
    assert set_log_level("debug") == "DEBUG"
    assert get_log_level() == "DEBUG"
    assert is_log_level_explicit() is True
    assert set_log_level("WARNING") == "WARN"
    assert get_log_level() == "WARN"
    assert set_log_level("nope") == "INFO"


def test_yaml_roundtrip_helpers(tmp_path):
    path = str(tmp_path / "settings.yaml")
    custom = str(tmp_path / "snaps")
    data = {
        "scan_workers": 6,
        "compress_snapshots": False,
        "use_mft": True,
        "search_memory_index": False,
        "temp_cleanup": False,
        "log_sanitize": False,
        "log_level": "DEBUG",
        "lang": "zh",
        "theme": "light",
        "snapshot_dir": custom,
    }
    _write_settings_yaml(path, data)
    # 新格式：顶层 common: 节；不再写 persist
    raw = open(path, encoding="utf-8").read()
    assert "common:" in raw
    assert "persist" not in raw
    assert "\n  scan_workers:" in raw or "\n  scan_workers: " in raw
    assert "search_memory_index: false" in raw
    assert "temp_cleanup: false" in raw
    assert "log_sanitize: false" in raw
    assert "log_level: DEBUG" in raw
    assert "log_to_file" not in raw
    loaded = _load_settings_yaml(path)
    assert "persist" not in loaded
    # common 为顶层节；值先是字符串，类型在 _apply_loaded 转
    common = loaded["common"]
    assert common["scan_workers"] == "6"
    assert common["compress_snapshots"] == "false"
    assert common["use_mft"] == "true"
    assert common["search_memory_index"] == "false"
    assert common["temp_cleanup"] == "false"
    assert common["log_sanitize"] == "false"
    assert common["log_level"] == "DEBUG"
    assert "log_to_file" not in common
    assert common["lang"] == "zh"
    assert common["theme"] == "light"
    assert common["snapshot_dir"] == os.path.abspath(custom)
    assert "ai" not in loaded
    _apply_loaded(loaded)
    assert get_scan_workers() == 6
    assert get_compress_snapshots() is False
    assert get_use_mft() is True
    assert get_search_memory_index() is False
    assert get_temp_cleanup() is False
    assert get_log_sanitize() is False
    assert is_log_sanitize_explicit() is True
    assert get_log_level() == "DEBUG"
    assert is_log_level_explicit() is True


def test_yaml_loads_legacy_flat_format(tmp_path):
    """旧版顶层扁平 YAML 仍可读取；persist 键可解析但不影响行为。"""
    path = str(tmp_path / "settings.yaml")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(
            "persist: true\n"
            "scan_workers: 4\n"
            "compress_snapshots: false\n"
            "use_mft: true\n"
            "lang: en\n"
            "theme: dark\n"
            "snapshot_dir: ''\n"
        )
    loaded = _load_settings_yaml(path)
    assert loaded.get("persist") == "true"
    assert loaded.get("scan_workers") == "4"
    assert loaded.get("compress_snapshots") == "false"
    assert loaded.get("use_mft") == "true"
    _apply_loaded(loaded)
    assert get_scan_workers() == 4
    assert get_compress_snapshots() is False
    assert get_use_mft() is True


def test_common_lang_present_for_startup_branch(tmp_path):
    """分节 YAML 的 lang 在 common 下；启动分支须用 _common_view，不能 ``\"lang\" in raw``。

    回归：旧逻辑只查顶层键，会把 common.lang 当成「无语言」并用系统 UI 覆盖。
    """
    from core.store import _common_view

    path = settings_path()
    set_lang("en")
    set_theme("dark")
    assert os.path.isfile(path)
    raw = open(path, encoding="utf-8").read()
    assert "common:" in raw
    assert "lang:" in raw

    loaded = _load_settings_yaml(path)
    # 分节格式：顶层没有 lang，只有 common.lang
    assert "lang" not in loaded or not isinstance(loaded.get("lang"), str)
    assert isinstance(loaded.get("common"), dict)
    assert loaded["common"].get("lang") == "en"

    common = _common_view(loaded)
    assert "lang" in common
    assert common["lang"] == "en"

    # 模拟 app.main 正确分支：有 common.lang 则保留 store（不写系统语言）
    store._lang = "zh"  # 假装被系统语言污染
    if "lang" in common:
        _apply_loaded(loaded)
    assert get_lang() == "en"

    # 旧扁平：_common_view 仍能看到顶层 lang
    flat = {"lang": "zh", "theme": "light"}
    assert _common_view(flat).get("lang") == "zh"
    assert "lang" not in _common_view({})


def test_wipe_app_data_delete_and_settings_only(tmp_path, monkeypatch):
    """卸载清理：删掉整个应用数据文件夹 / 仅删 settings.yaml。"""
    from core.store import wipe_app_data

    app_base = tmp_path / "WhoShitsOnMyC"
    app_base.mkdir()
    monkeypatch.setattr(store, "_app_base_dir_path", lambda: str(app_base))
    monkeypatch.setattr(store, "_app_base_dir", lambda: str(app_base))

    snaps = app_base / "snapshots"
    snaps.mkdir()
    (snaps / "a.db").write_bytes(b"x")
    conf = app_base / "settings.yaml"
    conf.write_text("common:\n  scan_workers: 4\n", encoding="utf-8")

    r = wipe_app_data(delete_data=True)
    assert r["ok"] is True
    assert r["deleted_data"] is True
    assert not app_base.exists()  # 整个 WhoShitsOnMyC 文件夹去掉

    # 仅删配置：目录本身保留
    app_base.mkdir()
    conf.write_text("common:\n  scan_workers: 4\n", encoding="utf-8")
    (app_base / "keep.me").write_text("y", encoding="utf-8")
    r2 = wipe_app_data(delete_data=False)
    assert r2["ok"] is True
    assert r2["deleted_data"] is False
    assert not conf.exists()
    assert (app_base / "keep.me").is_file()
    assert app_base.is_dir()


def test_wipe_app_data_leaves_custom_snapshot_dir(tmp_path, monkeypatch):
    """勾选删数据时：删掉应用数据根文件夹，不碰外部自定义快照目录。"""
    from core.store import wipe_app_data

    app_base = tmp_path / "appdata"
    app_base.mkdir()
    monkeypatch.setattr(store, "_app_base_dir_path", lambda: str(app_base))
    monkeypatch.setattr(store, "_app_base_dir", lambda: str(app_base))

    custom = tmp_path / "elsewhere_snaps"
    custom.mkdir()
    (custom / "keep.txt").write_text("safe", encoding="utf-8")
    (custom / "x.db").write_bytes(b"db")
    (custom / "y.dbz").write_bytes(b"dbz")
    store._snapshot_dir = str(custom)

    snaps = app_base / "snapshots"
    snaps.mkdir()
    (snaps / "builtin.db").write_bytes(b"b")

    r = wipe_app_data(delete_data=True)
    assert r["ok"] is True
    assert not app_base.exists()
    # 自定义目录完整保留
    assert custom.is_dir()
    assert (custom / "x.db").is_file()
    assert (custom / "y.dbz").is_file()
    assert (custom / "keep.txt").read_text(encoding="utf-8") == "safe"
    assert store.get_snapshot_dir_configured() == ""


def test_wipe_does_not_recreate_via_base_path(tmp_path, monkeypatch):
    """wipe 使用 path 版 API，不会因 makedirs 把目录又建出来。"""
    from core.store import wipe_app_data

    app_base = tmp_path / "WhoShitsOnMyC"
    app_base.mkdir()
    (app_base / "settings.yaml").write_text(
        "common:\n  scan_workers: 4\n", encoding="utf-8"
    )
    monkeypatch.setattr(store, "_app_base_dir_path", lambda: str(app_base))

    def boom_create():
        raise AssertionError("_app_base_dir should not be called during wipe")

    monkeypatch.setattr(store, "_app_base_dir", boom_create)
    r = wipe_app_data(delete_data=True)
    assert r["ok"] is True
    assert not app_base.exists()


def test_wipe_blocks_makedirs_after_delete(tmp_path, monkeypatch):
    """删数据后 _app_base_dir / builtin_snapshot_dir 不再重建目录。"""
    from core.store import wipe_app_data

    app_base = tmp_path / "WhoShitsOnMyC"
    app_base.mkdir()
    (app_base / "snapshots").mkdir()
    (app_base / "settings.yaml").write_text(
        "common:\n  scan_workers: 4\n", encoding="utf-8"
    )
    monkeypatch.setattr(store, "_app_base_dir_path", lambda: str(app_base))
    store._data_wiped = False

    r = wipe_app_data(delete_data=True)
    assert r["ok"] is True
    assert not app_base.exists()
    assert store._data_wiped is True

    # 即便再调会创建的 API，也不应把空夹建回来
    store._app_base_dir()
    store.builtin_snapshot_dir()
    assert not app_base.exists()
    assert not (app_base / "snapshots").exists()


def test_setters_auto_write_yaml(tmp_path):
    """改设置后自动写 YAML；值未变不强制要求，变化必有文件。"""
    path = settings_path()
    assert path.startswith(str(tmp_path))
    assert not os.path.isfile(path)

    set_scan_workers(3)
    set_compress_snapshots(False)
    set_use_mft(True)
    set_lang("zh")
    set_theme("light")
    custom = str(tmp_path / "my_snaps")
    set_snapshot_dir(custom)

    assert os.path.isfile(path)
    loaded = _load_settings_yaml(path)
    assert "persist" not in loaded
    common = loaded["common"]
    assert common.get("scan_workers") == "3"
    assert common.get("compress_snapshots") == "false"
    assert common.get("use_mft") == "true"
    assert common.get("lang") == "zh"
    assert common.get("theme") == "light"
    assert common.get("snapshot_dir") == os.path.abspath(custom)

    set_scan_workers(7)
    set_theme("dark")
    loaded2 = _load_settings_yaml(path)
    assert loaded2["common"].get("scan_workers") == "7"
    assert loaded2["common"].get("theme") == "dark"


def test_reset_settings_to_defaults_deletes_yaml(tmp_path):
    """恢复默认：删配置文件，内存回内置默认；不碰快照文件。"""
    set_scan_workers(9)
    set_compress_snapshots(False)
    set_use_mft(True)
    set_lang("en")
    set_theme("light")
    custom = str(tmp_path / "elsewhere")
    set_snapshot_dir(custom)
    path = settings_path()
    assert os.path.isfile(path)

    out = reset_settings_to_defaults(lang="zh")
    assert not os.path.isfile(path)
    assert out["scan_workers"] == default_scan_workers()
    assert out["compress_snapshots"] is True
    assert out["use_mft"] is True
    assert out["theme"] == "light"
    assert out["lang"] == "zh"
    assert out["snapshot_dir_configured"] == ""
    assert out["settings_file_exists"] is False
    assert get_scan_workers() == default_scan_workers()
    assert get_lang() == "zh"
    assert get_theme() == "light"
    assert get_snapshot_dir_configured() == ""


def test_snapshot_dir_custom_and_reset(tmp_path):
    builtin = builtin_snapshot_dir()
    assert default_snapshot_dir() == builtin
    assert get_snapshot_dir_configured() == ""

    custom = str(tmp_path / "elsewhere")
    effective = set_snapshot_dir(custom)
    assert effective == os.path.abspath(custom)
    assert os.path.isdir(effective)
    assert default_snapshot_dir() == effective
    # 新快照路径应落在自定义目录
    p = new_snapshot_path("C:\\Games")
    assert p.startswith(effective)

    back = set_snapshot_dir("")
    assert back == builtin
    assert get_snapshot_dir_configured() == ""


def test_apply_loaded_partial_keeps_missing_keys():
    """有 yaml 内容就覆盖；未写的项保持默认；persist 忽略。"""
    store._scan_workers = store.default_scan_workers()
    store._compress_snapshots = True
    store._use_mft = False
    _apply_loaded(
        {
            "persist": False,  # 旧键，忽略
            "scan_workers": 6,
            "use_mft": True,
        }
    )
    assert get_scan_workers() == 6
    assert get_use_mft() is True
    # compress 未出现 → 保持默认 True
    assert get_compress_snapshots() is True


def test_delete_blacklist_roundtrip_and_apply(tmp_path):
    """删除黑名单：apply 写入、YAML 往返、reset 恢复预置白名单且手动清空不被覆盖。"""
    from core import fs_delete

    entries = [
        {"path": r"C:\Windows", "mode": "prefix"},
        {"path": r"D:\keep", "mode": "exact"},
        {"path": r".*\\.tmp$", "mode": "regex"},
    ]
    out = apply_settings({"delete_blacklist": entries})
    got = out.get("delete_blacklist") or []
    assert any(e.get("path") == r"C:\Windows" and e.get("mode") == "prefix" for e in got)
    assert any(e.get("path") == r"D:\keep" and e.get("mode") == "exact" for e in got)

    path = settings_path()
    assert os.path.isfile(path)
    # 重新加载
    store._delete_blacklist = []
    store.reload_settings_from_disk()
    again = store.get_delete_blacklist()
    assert any(e.get("path") == r"C:\Windows" for e in again)

    store.reset_settings_to_defaults(lang="en")
    assert store.get_delete_blacklist() == fs_delete.default_delete_blacklist()

    # 用户显式清空并持久化后，重新从磁盘加载不得被强行写回默认项
    apply_settings({"delete_blacklist": []})
    assert store.get_delete_blacklist() == []
    store._delete_blacklist = fs_delete.default_delete_blacklist()
    store.reload_settings_from_disk()
    assert store.get_delete_blacklist() == []


def test_legacy_settings_below_125_restores_default_blacklist(tmp_path):
    """版本号为空或 < 1.2.5 的旧配置加载时自动恢复预置白名单；>= 1.2.5 保留用户配置。"""
    from core import fs_delete

    cfg = settings_path()
    os.makedirs(os.path.dirname(cfg), exist_ok=True)
    expected = fs_delete.default_delete_blacklist()

    # 1) 无 wsmc_version 且 delete_blacklist 为空的旧配置 -> 自动恢复默认预置
    with open(cfg, "w", encoding="utf-8") as fh:
        fh.write('common:\n  lang: zh\n  delete_blacklist: "[]"\n')
    store._delete_blacklist = []
    store.reload_settings_from_disk()
    assert store.get_delete_blacklist() == expected

    # 2) 1.2.4 老配置含自定义白名单 -> 补齐预置规则且保留老用户自定义项
    with open(cfg, "w", encoding="utf-8") as fh:
        fh.write(
            'wsmc_version: "1.2.4"\n'
            'common:\n'
            '  lang: zh\n'
            '  delete_blacklist: "[{\\"path\\":\\"D:\\\\\\\\MyKeep\\",\\"mode\\":\\"exact\\"}]"\n'
        )
    store._delete_blacklist = []
    store.reload_settings_from_disk()
    got = store.get_delete_blacklist()
    for item in expected:
        assert item in got
    assert {"path": r"D:\MyKeep", "mode": "exact"} in got

    # 3) >= 1.2.5 配置中用户显式清空为 [] -> 尊重用户配置，不强行恢复
    with open(cfg, "w", encoding="utf-8") as fh:
        fh.write('wsmc_version: "1.2.5"\ncommon:\n  lang: zh\n  delete_blacklist: "[]"\n')
    store._delete_blacklist = list(expected)
    store.reload_settings_from_disk()
    assert store.get_delete_blacklist() == []

    # 4) settings_dict 提供只读默认预置白名单，供设置页按钮一键恢复
    assert store.settings_dict()["default_delete_blacklist"] == expected


def test_legacy_perf_test_does_not_drop_restored_default_blacklist(tmp_path):
    """<1.2.5 旧配置在升级后先跑性能测速时，不得仅改写版本号而把旧空白名单留在磁盘。"""
    from core import fs_delete

    cfg = settings_path()
    os.makedirs(os.path.dirname(cfg), exist_ok=True)
    expected = fs_delete.default_delete_blacklist()

    with open(cfg, "w", encoding="utf-8") as fh:
        fh.write(
            'wsmc_version: "1.2.4"\n'
            'common:\n'
            '  lang: zh\n'
            '  delete_blacklist: "[]"\n'
            'ui:\n'
            '  ui_v2_welcome_seen: true\n'
        )
    store._delete_blacklist = []
    store.reload_settings_from_disk()
    assert store.get_delete_blacklist() == expected

    # 触发磁盘性能测速写盘
    ok = store.save_perf_test("C:\\", {"mode": "threads", "best": 4, "elapsed_s": 1.2})
    assert ok is True

    # 重载磁盘配置后，预置默认白名单依然完整存在
    store._delete_blacklist = []
    store.reload_settings_from_disk()
    assert store.get_delete_blacklist() == expected


def test_has_existing_usage_traces_distinguishes_legacy_with_delete_history(tmp_path):
    """无 settings.yaml 但含旧快照或 links.json 时，即使已有 delete_history.json 仍视为老用户；纯 1.2.5 新目录则否。"""
    legacy_root = tmp_path / "legacy_with_del_hist"
    (legacy_root / "snapshots").mkdir(parents=True)
    (legacy_root / "snapshots" / "old.db").write_bytes(b"db")
    (legacy_root / "delete_history.json").write_text('{"version":1,"items":[]}', encoding="utf-8")
    assert store._has_existing_usage_traces(str(legacy_root)) is True

    fresh_root = tmp_path / "fresh_with_del_hist"
    fresh_root.mkdir(parents=True)
    (fresh_root / "delete_history.json").write_text('{"version":1,"items":[]}', encoding="utf-8")
    assert store._has_existing_usage_traces(str(fresh_root)) is False


def test_apply_settings_batch_always_writes(tmp_path):
    """设置页「完成」：一次提交多项并写 yaml。"""
    custom = str(tmp_path / "batch_snaps")
    out = apply_settings(
        {
            "scan_workers": 5,
            "compress_snapshots": False,
            "use_mft": True,
            "log_sanitize": False,
            "log_level": "DEBUG",
            "snapshot_dir": custom,
            "persist_settings": False,  # 旧键忽略，仍写盘
        }
    )
    assert get_log_sanitize() is False
    assert is_log_sanitize_explicit() is True
    assert get_log_level() == "DEBUG"
    assert is_log_level_explicit() is True
    assert out["scan_workers"] == 5
    assert out["compress_snapshots"] is False
    assert out["use_mft"] is True
    assert out["log_level"] == "DEBUG"
    assert "log_to_file" not in out
    assert "persist_settings" not in out
    assert out["snapshot_dir_is_custom"] is True
    assert out["settings_file_exists"] is True
    path = settings_path()
    assert os.path.isfile(path)
    loaded = _load_settings_yaml(path)
    common = loaded["common"]
    assert common.get("scan_workers") == "5"
    assert common.get("compress_snapshots") == "false"
    assert common.get("use_mft") == "true"
    assert common.get("log_level") == "DEBUG"
    assert "log_to_file" not in common
    assert common.get("snapshot_dir") == os.path.abspath(custom)
    assert "persist" not in loaded
    assert "persist" not in common


def test_apply_settings_migrates_snapshots(tmp_path):
    """更改快照目录时把原目录 .db/.dbz 迁到新目录。"""
    src = tmp_path / "src_snaps"
    dst = tmp_path / "dst_snaps"
    src.mkdir()
    a = src / "a.db"
    b = src / "b.dbz"
    _write(str(a), "C:\\", 100, when=1.0)
    b.write_bytes(b"pk\x03\x04fake")  # 非完整 zip 也算文件名命中迁移
    # 非快照文件不应迁移
    (src / "notes.txt").write_text("x", encoding="utf-8")

    store._snapshot_dir = str(src)
    events: list[dict] = []
    out = apply_settings(
        {"snapshot_dir": str(dst)},
        progress=events.append,
    )
    assert out["snapshot_dir_changed"] is True
    assert out["migrate"]["moved"] == 2
    assert out["migrate"]["failed"] == 0
    assert out["migrate"]["total"] == 2
    assert not a.exists()
    assert not b.exists()
    assert (dst / "a.db").is_file()
    assert (dst / "b.dbz").is_file()
    assert (src / "notes.txt").is_file()
    # progress：start + 每个文件一次
    assert events and events[0]["status"] == "start" and events[0]["total"] == 2
    assert len(events) == 3
    assert events[-1]["done"] == 2 and events[-1]["moved"] == 2
    assert os.path.isfile(settings_path())

    # 目标已有同名且大小一致 → 跳过，源文件保留
    same = src / "same.db"
    _write(str(same), "D:\\", 50, when=2.0)
    (dst / "same.db").write_bytes(same.read_bytes())
    store._snapshot_dir = str(src)
    out2 = apply_settings({"snapshot_dir": str(dst)})
    assert out2["migrate"]["skipped"] >= 1
    assert (dst / "same.db").read_bytes() == same.read_bytes()
    assert same.is_file()

    # 目标已有同名但大小不一致 → 改名后并存，目标文件不被覆盖
    c = src / "c.db"
    _write(str(c), "D:\\", 50, when=2.0)
    c_bytes = c.read_bytes()
    (dst / "c.db").write_bytes(b"existing")
    store._snapshot_dir = str(src)
    out3 = apply_settings({"snapshot_dir": str(dst)})
    assert out3["migrate"]["moved"] >= 1
    assert out3["migrate"]["failed"] == 0
    assert (dst / "c.db").read_bytes() == b"existing"
    renamed = dst / "c (2).db"
    assert renamed.read_bytes() == c_bytes
    assert not c.exists()


def test_apply_loaded_empty_keeps_defaults():
    store._scan_workers = 5
    store._use_mft = False
    _apply_loaded({})
    assert get_scan_workers() == 5
    assert get_use_mft() is False


def test_yaml_ignores_legacy_ai_section_and_unknown_keys(tmp_path):
    """历史 settings.yaml 含 ai: 节与未知节时能静默兼容，不读入内存也不写回。"""
    path = str(tmp_path / "settings.yaml")
    legacy_secret = "sk-legacy-do-not-load-12345"
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(
            "common:\n"
            "  scan_workers: 8\n"
            "  future_flag: true\n"
            "ai:\n"
            "  enabled: true\n"
            "  model: m1\n"
            f'  api_key: "{legacy_secret}"\n'
            "  mystery: keep-me\n"
            "other:\n"
            "  foo: bar\n"
        )
    loaded = _load_settings_yaml(path)
    assert set(loaded.keys()) >= {"common", "ai", "other"}
    assert loaded["common"].get("scan_workers") == "8"
    assert loaded["common"].get("future_flag") == "true"
    assert loaded.get("other") == {"foo": "bar"}

    store._scan_workers = store.default_scan_workers()
    _apply_loaded(loaded)
    assert get_scan_workers() == 8
    snap = store.settings_dict()
    assert "ai" not in snap
    assert legacy_secret not in str(snap)

    # 重新写盘后不再保留历史 ai: 节与密钥
    store._write_settings_yaml(path, store._settings_payload())
    rewritten = open(path, encoding="utf-8").read()
    assert "\nai:" not in rewritten
    assert legacy_secret not in rewritten


# ---- 工具侧栏状态持久化 ----


def test_tool_panel_defaults():
    assert store.get_tool_panel_open() is False
    assert store.get_tool_panel_width() == 340
    assert store.has_explicit_tool_panel_open() is False


def test_tool_panel_set_open_marks_explicit_and_persists():
    assert store.set_tool_panel_open(True) is True
    assert store.has_explicit_tool_panel_open() is True
    d = store.settings_dict()
    assert d["ui_tool_panel_open"] is True
    assert d["ui_tool_panel_open_explicit"] is True
    # 写盘后重读，值不丢
    store._persist()
    _apply_loaded(_load_settings_yaml(settings_path()))
    assert store.get_tool_panel_open() is True


def test_tool_panel_width_clamped():
    assert store.set_tool_panel_width(100) == 240
    assert store.set_tool_panel_width(99999) == 640
    assert store.set_tool_panel_width("abc") == 340
    assert store.get_tool_panel_width() == 340


def test_apply_settings_tool_panel_keys():
    apply_settings({"ui_tool_panel_open": True, "ui_tool_panel_width": 500})
    assert store.get_tool_panel_open() is True
    assert store.get_tool_panel_width() == 500
    assert store.has_explicit_tool_panel_open() is True
    # 宽度非法值按夹取/默认处理
    apply_settings({"ui_tool_panel_width": 999999})
    assert store.get_tool_panel_width() == 640


def test_apply_settings_ui_toast_timing():
    """提示停留时间写入后返回；越界值收拢，上限不低于起始值。"""
    res = apply_settings(
        {
            "ui_toast_info_base": 3,
            "ui_toast_info_max": 15,
            "ui_toast_warn_base": 7,
            "ui_toast_warn_max": 40,
        }
    )
    assert res["ui_toast_info_base"] == 3
    assert res["ui_toast_info_max"] == 15
    assert res["ui_toast_warn_base"] == 7
    assert res["ui_toast_warn_max"] == 40

    store.reload_settings_from_disk()
    again = store.settings_dict()
    assert again["ui_toast_info_base"] == 3
    assert again["ui_toast_info_max"] == 15
    assert again["ui_toast_warn_base"] == 7
    assert again["ui_toast_warn_max"] == 40

    res = apply_settings(
        {
            "ui_toast_info_base": 99,
            "ui_toast_info_max": 1,
            "ui_toast_warn_base": 0,
            "ui_toast_warn_max": 999,
        }
    )
    assert res["ui_toast_info_base"] == 20
    assert res["ui_toast_info_max"] == 20
    assert res["ui_toast_warn_base"] == 1
    assert res["ui_toast_warn_max"] == 120


def test_migrate_tool_panel_state_folds_width_closed():
    store.set_window_size(1200, 800, persist=False)
    store.migrate_tool_panel_state(False, 340)
    assert store.has_explicit_tool_panel_open() is True
    assert store.get_tool_panel_open() is False
    # 老语义的 1200 是收起态实际宽度 → 新语义存储宽度 = 1200 + 340
    assert store.get_window_size() == (1540, 800)
    # 只迁移一次，第二次调用不生效
    store.migrate_tool_panel_state(True, 500)
    assert store.get_tool_panel_open() is False
    assert store.get_tool_panel_width() == 340


def test_migrate_tool_panel_state_open_keeps_width():
    store.set_window_size(1200, 800, persist=False)
    store.migrate_tool_panel_state(True, 340)
    # 老语义下侧栏不改窗口宽度，展开态的存储宽度就是实际宽度
    assert store.get_window_size() == (1200, 800)
    assert store.get_tool_panel_open() is True


def test_reset_clears_tool_panel_state():
    store.set_tool_panel_open(True)
    store.set_tool_panel_width(500)
    reset_settings_to_defaults(lang="en")
    assert store.get_tool_panel_open() is False
    assert store.get_tool_panel_width() == 340
    assert store.has_explicit_tool_panel_open() is False


def test_multiselect_prefs_default_on_and_roundtrip():
    """多选的两个开关默认开；关掉后写盘、重读、恢复默认都跟得上。"""
    d = store.settings_dict()
    assert d["ui_multiselect_exit_after_add"] is True
    assert d["ui_multiselect_double_esc"] is True
    apply_settings(
        {
            "ui_multiselect_exit_after_add": False,
            "ui_multiselect_double_esc": False,
        }
    )
    assert store.settings_dict()["ui_multiselect_exit_after_add"] is False
    assert store.settings_dict()["ui_multiselect_double_esc"] is False
    # 写盘后重读，关掉的状态不丢
    _apply_loaded(_load_settings_yaml(settings_path()))
    assert store.settings_dict()["ui_multiselect_exit_after_add"] is False
    assert store.settings_dict()["ui_multiselect_double_esc"] is False
    reset_settings_to_defaults(lang="en")
    d = store.settings_dict()
    assert d["ui_multiselect_exit_after_add"] is True
    assert d["ui_multiselect_double_esc"] is True


def test_pinned_snapshots_roundtrip(tmp_path):
    """置顶列表：保留置顶顺序、去空白与重复项、写盘重读、恢复默认清空。"""
    a = str(tmp_path / "snaps" / "a.db")
    b = str(tmp_path / "snaps" / "b.db")
    assert store.get_pinned_snapshots() == []
    assert set_pinned_snapshots([b, a, "", "  ", a]) == [b, a]
    _apply_loaded(_load_settings_yaml(settings_path()))
    assert store.get_pinned_snapshots() == [b, a]
    assert store.settings_dict()["pinned_snapshots"] == [b, a]
    # 整体替换走 apply_settings 也认
    apply_settings({"pinned_snapshots": [a]})
    assert store.get_pinned_snapshots() == [a]
    reset_settings_to_defaults(lang="en")
    assert store.get_pinned_snapshots() == []


def test_snapshot_order_and_sort_roundtrip(tmp_path):
    """手动排序与排序模式：默认值、去重归一、YAML 落盘重读、恢复默认清空。"""
    a = str(tmp_path / "snaps" / "a.db")
    b = str(tmp_path / "snaps" / "b.db")
    assert store.get_snapshot_order() == []
    assert store.get_snapshot_sort() == "time-desc"

    assert set_snapshot_order([b, a, "", "  ", a.upper()]) == [b, a]
    assert set_snapshot_sort("manual") == "manual"
    assert set_snapshot_sort("NAME-ASC") == "name-asc"
    assert set_snapshot_sort("invalid_mode") == "time-desc"
    assert set_snapshot_sort("manual") == "manual"

    yaml_text = open(settings_path(), encoding="utf-8").read()
    assert "pinned_snapshots:" in yaml_text
    assert "snapshot_order:" in yaml_text
    assert "snapshot_sort: manual" in yaml_text

    store._reset_settings_in_memory(lang="en")
    assert store.get_snapshot_order() == []
    assert store.get_snapshot_sort() == "time-desc"

    _apply_loaded(_load_settings_yaml(settings_path()))
    assert store.get_snapshot_order() == [b, a]
    assert store.get_snapshot_sort() == "manual"
    assert store.settings_dict()["snapshot_order"] == [b, a]
    assert store.settings_dict()["snapshot_sort"] == "manual"

    apply_settings({"snapshot_order": [a], "snapshot_sort": "bogus"})
    assert store.get_snapshot_order() == [a]
    assert store.get_snapshot_sort() == "time-desc"

    reset_settings_to_defaults(lang="en")
    assert store.get_snapshot_order() == []
    assert store.get_snapshot_sort() == "time-desc"


def test_snapshot_order_and_sort_persist_failure_rollback_and_dir_migration(tmp_path, monkeypatch):
    """写盘失败时回滚内存值；迁移 snapshot_dir 时自动重映射 snapshot_order 路径。"""
    old_dir = tmp_path / "old_snaps"
    new_dir = tmp_path / "new_snaps"
    old_dir.mkdir()
    new_dir.mkdir()
    set_snapshot_dir(str(old_dir))

    root_db = str(old_dir / "root.db")
    sub_dir = old_dir / "grp"
    sub_dir.mkdir()
    sub_db = str(sub_dir / "sub.db")
    _write(root_db, r"C:\\", 100, 1.0)
    _write(sub_db, r"D:\\", 200, 2.0)

    set_snapshot_order([sub_db, root_db])
    set_snapshot_sort("manual")

    # 迁移目录应同步更新 snapshot_order
    res = apply_settings({"snapshot_dir": str(new_dir)})
    assert res.get("snapshot_dir_changed") is True
    expected_sub = os.path.abspath(str(new_dir / "grp" / "sub.db"))
    expected_root = os.path.abspath(str(new_dir / "root.db"))
    assert store.get_snapshot_order() == [expected_sub, expected_root]

    # 写盘失败回滚
    def _boom():
        raise OSError("disk full")

    monkeypatch.setattr(store, "_persist", _boom)
    with pytest.raises(OSError):
        set_snapshot_order([expected_root])
    assert store.get_snapshot_order() == [expected_sub, expected_root]

    with pytest.raises(OSError):
        set_snapshot_sort("name-desc")
    assert store.get_snapshot_sort() == "manual"

    with pytest.raises(OSError):
        store.set_snapshot_order_and_sort([expected_root], "time-asc")
    assert store.get_snapshot_order() == [expected_sub, expected_root]
    assert store.get_snapshot_sort() == "manual"


@pytest.mark.parametrize(
    "text",
    [
        r"D:\new\snaps",
        r"C:\Users\name\data",
        r"D:\normal\path",
        r"D:\notes",
        "第一行\n第二行\n第三行",
        '路径里包含 "双引号" 的文本',
        r"D:\folder" + "\\",
        r"D:\new\snaps" + "\n真实换行\n" + r"尾段\normal",
        r"C:\path\qunknown",
    ],
)
def test_yaml_quote_unquote_roundtrip(text):
    """字面反斜杠、真实换行、双引号与未知转义必须原样往返。"""
    from core.store_values import _yaml_quote, _yaml_unquote

    encoded = _yaml_quote(text)
    assert encoded.startswith('"') and encoded.endswith('"')
    assert _yaml_unquote(encoded) == text


def test_yaml_unquote_keeps_unknown_escape():
    from core.store_values import _yaml_unquote

    assert _yaml_unquote(r'"C:\path\qtest"') == r"C:\path\qtest"
    assert _yaml_unquote(r'"C:\path\temp"') == r"C:\path\temp"
    # 未加引号的手写路径也按字面读取，不再把其中的反斜杠按转义消费。
    assert _yaml_unquote(r"C:\path\normal") == r"C:\path\normal"


def test_settings_yaml_snapshot_dir_backslash_roundtrip(tmp_path):
    """settings.yaml 里的 Windows 路径读回后不能被拆成换行。"""
    if os.name != "nt":
        pytest.skip("Windows 路径格式")
    paths = [
        r"D:\new\snaps",
        r"C:\Users\name\data",
        r"D:\normal\path",
        r"D:\notes",
        r"D:\trailing" + "\\",
    ]
    for idx, expected in enumerate(paths):
        conf = tmp_path / f"settings-{idx}.yaml"
        _write_settings_yaml(
            str(conf),
            {"scan_workers": 4, "snapshot_dir": expected},
        )
        loaded = _load_settings_yaml(str(conf))
        assert loaded["common"]["snapshot_dir"] == expected
        _apply_loaded(loaded)
        assert get_snapshot_dir_configured() == os.path.abspath(expected)


def test_migrate_data_root_counts_unreadable_source(tmp_path, monkeypatch):
    """旧目录里的文件存在但读不到时计为失败，不能静默当成零个文件。"""
    from core import store_paths

    src = tmp_path / "old"
    dst = tmp_path / "new"
    src.mkdir()
    dst.mkdir()
    (src / "settings.yaml").write_text("common: {}\n", encoding="utf-8")
    real_stat = os.stat

    def fake_stat(path, *args, **kwargs):
        if os.path.basename(str(path)) == "settings.yaml":
            raise PermissionError("denied")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(store_paths.os, "stat", fake_stat)
    result = store_paths.migrate_data_root(
        str(src), str(dst), ("settings.yaml",)
    )
    assert result["moved"] == 0
    assert result["failed"] >= 1
    assert result["errors"]
    monkeypatch.undo()
    assert (src / "settings.yaml").is_file()
    assert not (dst / "settings.yaml").exists()


def test_migrate_data_root_counts_unreadable_snapshot_dir(tmp_path, monkeypatch):
    """旧快照目录 stat 不到时计为失败，不能当成没有快照。"""
    from core import store_paths

    src = tmp_path / "old"
    dst = tmp_path / "new"
    (src / "snapshots").mkdir(parents=True)
    dst.mkdir()
    real_stat = os.stat

    def fake_stat(path, *args, **kwargs):
        if os.path.basename(str(path)) == "snapshots":
            raise PermissionError("denied")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(store_paths.os, "stat", fake_stat)
    result = store_paths.migrate_data_root(str(src), str(dst), ())
    assert result["failed"] >= 1
    assert result["errors"]


def test_wipe_blocks_persist_after_delete(tmp_path, monkeypatch):
    """删数据后后台保存设置不能再把目录和 settings.yaml 建回来。"""
    from core.store import wipe_app_data

    app_base = tmp_path / "WhoShitsOnMyC"
    app_base.mkdir()
    (app_base / "settings.yaml").write_text(
        "common:\n  scan_workers: 4\n", encoding="utf-8"
    )
    monkeypatch.setattr(store, "_app_base_dir_path", lambda: str(app_base))
    monkeypatch.setattr(store, "_app_base_dir", lambda: str(app_base))
    store._data_wiped = False

    r = wipe_app_data(delete_data=True)
    assert r["ok"] is True
    assert not app_base.exists()

    store.set_window_size(900, 700)
    assert not app_base.exists()


def test_wipe_resets_memory_settings_without_ai(tmp_path, monkeypatch):
    """删数据后内存里的设置全部回默认，且不存在残留 AI 配置。"""
    from core.store import wipe_app_data

    app_base = tmp_path / "WhoShitsOnMyC"
    app_base.mkdir()
    monkeypatch.setattr(store, "_app_base_dir_path", lambda: str(app_base))
    monkeypatch.setattr(store, "_app_base_dir", lambda: str(app_base))
    store._data_wiped = False
    store.set_scan_workers(7)

    r = wipe_app_data(delete_data=True)
    assert r["ok"] is True
    assert store.get_scan_workers() == store.default_scan_workers()
    assert "ai" not in store.settings_dict()


def test_size_source_apply_and_persist(tmp_path, monkeypatch):
    """设置页保存后内存、返回值与 YAML 三处必须一致。

    这一项走 apply_settings 这条批量路径，漏声明全局变量时它只会改到一个
    函数内的临时名字：内存不变、写回磁盘的是旧值、返回给界面的也是旧值，
    表现就是设置页切换后重开又弹回默认。
    """
    from core import store as _store

    # 设置文件的绝对路径优先取数据根，必须一起指到临时目录
    monkeypatch.setattr(_store, "_app_data_root", str(tmp_path))
    _store.apply_settings({"size_source": "logical"})
    assert _store.get_size_source() == "logical"
    assert _store.settings_dict()["size_source"] == "logical"

    text = (tmp_path / "settings.yaml").read_text(encoding="utf-8")
    assert "size_source: logical" in text

    _store.apply_settings({"size_source": "actual"})
    assert _store.get_size_source() == "actual"


def test_size_source_setter_returns_effective_value(tmp_path, monkeypatch):
    """单项设置器要返回生效值，不是别的设置项。"""
    from core import store as _store

    monkeypatch.setattr(_store, "_app_data_root", str(tmp_path))
    assert _store.set_size_source("logical") == "logical"
    assert _store.get_size_source() == "logical"
    assert _store.set_size_source("bogus") == "actual"


def test_reset_settings_restores_size_source(tmp_path, monkeypatch):
    """恢复默认设置必须把口径也复位，否则当前会话仍按旧口径取数。"""
    from core import store as _store

    monkeypatch.setattr(_store, "_app_data_root", str(tmp_path))
    _store.apply_settings({"size_source": "logical"})
    assert _store.get_size_source() == "logical"

    _store.reset_settings_to_defaults()
    assert _store.get_size_source() == "actual"


def test_set_theme_returns_effective_value(tmp_path, monkeypatch):
    """主题设置器要返回生效值：调用方拿它去刷原生标题栏，返回空会让标题栏停在上一个主题。"""
    from core import store as _store

    monkeypatch.setattr(_store, "_app_data_root", str(tmp_path))
    assert _store.set_theme("dark") == "dark"
    assert _store.resolve_theme(_store.set_theme("dark")) == "dark"


def test_settings_yaml_records_and_tracks_wsmc_version(tmp_path, monkeypatch):
    """settings.yaml 自动记录修改它的 wsmc_version，并保留旧文件版本供迁移判断。"""
    import version
    from core import store as _store

    monkeypatch.setattr(_store, "_app_data_root", str(tmp_path))
    cfg = tmp_path / "settings.yaml"

    # 1) 旧版无 wsmc_version 字段的配置：读取后返回空串
    cfg.write_text(
        "# WhoShitsOnMyC settings — legacy\ncommon:\n  scan_workers: 6\n",
        encoding="utf-8",
    )
    _store.reload_settings_from_disk()
    assert _store.get_settings_wsmc_version() == ""
    assert _store.settings_dict()["wsmc_version"] == ""

    # 2) 旧版带历史版本号（含 v 前缀）：加载后归一化保留旧版本号，便于启动判断
    cfg.write_text(
        "# WhoShitsOnMyC settings — old\nwsmc_version: \"v1.2.0\"\ncommon:\n  scan_workers: 6\n",
        encoding="utf-8",
    )
    _store.reload_settings_from_disk()
    assert _store.get_settings_wsmc_version() == "1.2.0"
    assert _store.settings_dict()["wsmc_version"] == "1.2.0"

    # 3) 修改任一设置并写盘：settings.yaml 顶层更新为当前 wsmc 版本
    _store.apply_settings({"scan_workers": 8})
    assert _store.get_settings_wsmc_version() == version.__version__
    assert _store.settings_dict()["wsmc_version"] == version.__version__
    text = cfg.read_text(encoding="utf-8")
    assert f'wsmc_version: "{version.__version__}"' in text
    loaded = _load_settings_yaml(str(cfg))
    assert loaded.get("wsmc_version") == version.__version__

    # 4) 局部更新 perf_tests（走 _patch_settings_yaml_perf_tests）也同步刷新旧文件的 wsmc_version
    cfg.write_text(
        "# WhoShitsOnMyC settings — old\nwsmc_version: \"1.1.0\"\ncommon:\n  scan_workers: 8\n",
        encoding="utf-8",
    )
    assert _store._patch_settings_yaml_perf_tests(str(cfg), "C|1|2|3|4") is True
    patched = _load_settings_yaml(str(cfg))
    assert patched.get("wsmc_version") == version.__version__
    assert patched["common"]["perf_tests"] == "C|1|2|3|4"

    # 5) 恢复默认设置会删除 settings.yaml 并清空内存版本记录
    _store.reset_settings_to_defaults()
    assert _store.get_settings_wsmc_version() == ""
    assert _store.settings_dict()["wsmc_version"] == ""


def test_patch_settings_yaml_perf_tests_preserves_unicode_line_separators(tmp_path):
    """_patch_settings_yaml_perf_tests 必须与 _parse_settings_text 拆行规则一致，不劈裂 \\u2028/\\u2029/\\x85。"""
    import version
    from core import store as _store

    cfg = tmp_path / "settings.yaml"
    original = (
        "# WhoShitsOnMyC settings\n"
        'wsmc_version: "1.0.0"\n'
        "common:\n"
        "  scan_workers: 4\n"
        '  perf_tests: ""\n'
        '  custom_note: "前段\u2028行分隔\u2029段落\x85控制"\n'
    )
    cfg.write_bytes(original.encode("utf-8"))

    assert _store._patch_settings_yaml_perf_tests(str(cfg), "C|1|2|3|4") is True

    text = cfg.read_text(encoding="utf-8")
    assert not text.endswith("\n\n")
    loaded = _load_settings_yaml(str(cfg))
    assert loaded.get("wsmc_version") == version.__version__
    assert loaded["common"]["perf_tests"] == "C|1|2|3|4"
    assert loaded["common"]["custom_note"] == "前段\u2028行分隔\u2029段落\x85控制"
