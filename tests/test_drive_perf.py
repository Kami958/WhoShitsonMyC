"""按盘性能参数：编解码、默认回落、写盘往返与扫描取用。"""

import io
import os

import pytest

from core import store
from core.store_values import _drive_perf_from_yaml, _drive_perf_to_yaml
from core.store_yaml import _write_settings_yaml


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "_app_base_dir", lambda: str(tmp_path))
    monkeypatch.setattr(store, "_drive_perf", {})
    monkeypatch.setattr(store, "_scan_workers", 4)
    monkeypatch.setattr(store, "_mft_procs", 0)
    yield


def test_drive_perf_roundtrip_text():
    text = _drive_perf_to_yaml(
        {"C": {"mft_read": 1, "dir_threads": 4, "mft_procs": 11}}
    )
    assert text == "C|1|4|11"
    assert _drive_perf_from_yaml(text) == {
        "C": {"mft_read": 1, "dir_threads": 4, "mft_procs": 11}
    }


def test_drive_perf_skips_broken_entries():
    assert _drive_perf_from_yaml("坏;E|1|2;C|1|4|11") == {
        "C": {"mft_read": 1, "dir_threads": 4, "mft_procs": 11}
    }


def test_effective_values_fall_back_to_defaults():
    # 没单独设过的盘：读取线程 1、目录遍历跟随全局、进程数跟随全局自动
    eff = store.get_drive_effective("D:\\")
    assert eff == {"mft_read": 1, "dir_threads": 4, "mft_procs": 0}

    store.set_drive_perf("D", mft_read=2, dir_threads=8, mft_procs=6)
    assert store.get_drive_effective("D") == {
        "mft_read": 2,
        "dir_threads": 8,
        "mft_procs": 6,
    }


def test_clearing_one_item_returns_to_default():
    store.set_drive_perf("C", mft_read=2, dir_threads=8, mft_procs=6)
    store.set_drive_perf("C", dir_threads=0)
    assert store.get_drive_perf("C")["dir_threads"] == 0
    assert store.get_drive_effective("C")["dir_threads"] == 4


def test_drive_perf_survives_reload():
    store.set_drive_perf("C", mft_read=3, dir_threads=6, mft_procs=5)
    path = store.settings_path()
    _write_settings_yaml(path, store._settings_payload())
    text = io.open(path, encoding="utf-8").read()
    assert "drives: \"C|3|6|5\"" in text

    store._drive_perf.clear()
    store._apply_loaded({"common": {"drives": "C|3|6|5"}})
    assert store.get_drive_perf("C") == {
        "mft_read": 3,
        "dir_threads": 6,
        "mft_procs": 5,
    }


def test_unknown_drive_letter_is_ignored():
    assert store.get_drive_perf("") == {"mft_read": 0, "dir_threads": 0, "mft_procs": 0}
    assert store.set_drive_perf("", mft_read=2) == {}

def test_perf_test_survives_reload(tmp_path, monkeypatch):
    """测试结果写进配置后，重开程序还能读回来。"""
    monkeypatch.setattr(store, "_app_base_dir", lambda: str(tmp_path))
    monkeypatch.setattr(store, "_perf_tests", {})
    payload = store._settings_payload()
    payload["perf_tests"] = store._perf_tests_to_yaml(
        {
            "C": {
                "procs": {"read_s": 7.5, "single_parse_s": 22.0, "per_proc_mb": 41},
                "threads": {"points": [[1, 6.2], [4, 5.0]], "sample": 150000},
            }
        }
    )
    store._write_settings_yaml(store.settings_path(), payload)
    text = io.open(store.settings_path(), encoding="utf-8").read()
    assert "perf_tests:" in text
    assert "single_parse_s" in text

    store._perf_tests.clear()
    store._apply_loaded(store._load_settings_yaml(store.settings_path()))
    back = store.get_perf_test("C")
    assert round(float(back["procs"]["single_parse_s"]), 1) == 22.0
    assert len(back["threads"]["points"]) == 2


def test_perf_test_bad_text_is_ignored():
    """坏串或空串一律当没有，不让界面拿到半截数据。"""
    assert store._perf_tests_from_yaml("") == {}
    assert store._perf_tests_from_yaml("not json") == {}
    assert store._perf_tests_from_yaml("[1,2,3]") == {}

def test_save_then_reload_keeps_both_kinds(tmp_path, monkeypatch):
    """一次测试的两组结果分别保存，重测一组不抹掉另一组，且都能从盘上读回。

    实测数据测完就落盘：用户即使本次不改任何设置，下次打开也应能看到曲线。
    """
    monkeypatch.setattr(store, "_app_base_dir", lambda: str(tmp_path))
    monkeypatch.setattr(store, "_perf_tests", {})
    assert store.save_perf_test("Z", {"procs": {"read_s": 7.5, "single_parse_s": 22.0}})
    assert store.save_perf_test("Z", {"threads": {"points": [[1, 6.0], [4, 5.0]], "sample": 150000}})
    mem = store.get_perf_test("Z")
    assert round(float(mem["procs"]["single_parse_s"]), 1) == 22.0
    assert len(mem["threads"]["points"]) == 2

    # 不点保存也能从盘上读回，两组都在
    store._perf_tests.clear()
    store._apply_loaded(store._load_settings_yaml(store.settings_path()))
    disk = store.get_perf_test("Z")
    assert round(float(disk["procs"]["single_parse_s"]), 1) == 22.0
    assert len(disk["threads"]["points"]) == 2


def test_split_mft_memory_model_realistic_scaling():
    """共享基数 + 每线程增量模型：实测总内存约 400 MB 时 16 线程预计值应贴近实测而非翻倍到 1600+ MB。"""
    from core.perf_probe import split_mft_memory_model

    assert split_mft_memory_model(0.0, 4) == (0.0, 0.0)
    base_mb, per_mb = split_mft_memory_model(400.0, 4)
    assert abs((base_mb + 4 * per_mb) - 400.0) < 0.2
    est_16 = base_mb + 16 * per_mb
    assert 400.0 <= est_16 <= 520.0


def test_can_read_mft_volume_ignores_use_mft_toggle(monkeypatch):
    """性能测试探测 MFT 卷能力时不受 use_mft 开关关闭影响，而扫描侧 is_mft_eligible 仍遵守开关。"""
    from core.mft import scan as mft_scan

    monkeypatch.setattr(mft_scan, "_is_admin", lambda: True)
    monkeypatch.setattr(mft_scan, "is_ntfs_volume", lambda _root: True)
    monkeypatch.delenv("WSMC_DISABLE_MFT", raising=False)
    monkeypatch.delenv("WSMC_USE_MFT", raising=False)
    monkeypatch.setattr(store, "get_use_mft", lambda: False)

    assert mft_scan.can_read_mft_volume("C:\\") is True
    assert mft_scan.is_mft_eligible("C:\\") is False


def test_frontend_perf_mem_requires_new_base_model():
    """前端仅按新模型 (base_mem_mb + n * per_proc_mb) 计算内存；缺少 base_mem_mb 的旧数据返回 null。"""
    import json
    import pathlib
    import subprocess

    js_path = pathlib.Path(__file__).resolve().parent.parent / "web" / "js" / "settings.js"
    src = js_path.read_text(encoding="utf-8")
    start = src.index("function _perfMemModel(")
    end = src.index("// 解析线程数推荐值：")
    snippet = src[start:end]
    script = (
        snippet
        + "\nconst legacy = { per_proc_mb: 154.7 };\n"
        + "const fresh = { base_mem_mb: 376, per_proc_mb: 6 };\n"
        + "console.log(JSON.stringify({ legacy: _perfMemAt(12, legacy), m1: _perfMemAt(1, fresh), m12: _perfMemAt(12, fresh) }));\n"
    )
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    out = json.loads(res.stdout.strip())
    assert out["legacy"] is None
    assert out["m1"] == 382
    assert out["m12"] == 448


def test_perf_suggestion_balances_time_gain_with_memory(monkeypatch):
    """推荐点采用边际时间收益与内存成本平衡：前后端对齐且不卡在慢速档位。"""
    import json
    import pathlib
    import subprocess
    from core import perf_probe

    monkeypatch.setattr(perf_probe, "_MAX_PROCS", 12)
    # D(2.86s) -> 2, E(6.20s) -> 4, C(18.93s) -> 6, F(38.52s) -> 9
    assert perf_probe.compute_mft_proc_suggestion(1.09, 2.86, 1, per_thread_mb=6.0)[2] == 2
    assert perf_probe.compute_mft_proc_suggestion(3.27, 6.20, 1, per_thread_mb=6.0)[2] == 4
    assert perf_probe.compute_mft_proc_suggestion(10.45, 18.93, 1, per_thread_mb=6.0)[2] == 6
    assert perf_probe.compute_mft_proc_suggestion(2.29, 38.52, 1, per_thread_mb=6.0)[2] == 9

    js_path = pathlib.Path(__file__).resolve().parent.parent / "web" / "js" / "settings.js"
    src = js_path.read_text(encoding="utf-8")
    start = src.index("function _perfMemModel(")
    end = src.index("// 目录遍历模式：")
    snippet = src[start:end]
    script = (
        "const MFT_PROCS_MAX = 12;\n"
        + snippet
        + "\nconst cases = [2.86, 6.20, 18.93, 38.52].map(s => _perfBestPoint({single_parse_s: s, base_mem_mb: 300, per_proc_mb: 6}));\n"
        + "console.log(JSON.stringify(cases));\n"
    )
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    assert json.loads(res.stdout.strip()) == [2, 4, 6, 9]
