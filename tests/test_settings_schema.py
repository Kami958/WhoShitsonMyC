"""设置项元数据注册表与后端 settings.schema 接口测试（含 apply_settings 防漂移校验）。"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from backend.protocol import MODE_LONG_TASK
from backend.service import create_backend_service
from core import store


def _extract_apply_settings_keys() -> set[str]:
    """用 AST 从 core/store.py 的 apply_settings 中自动提取所有 'key' in payload 的键名。"""
    store_path = Path(store.__file__)
    tree = ast.parse(store_path.read_text(encoding="utf-8"), filename=str(store_path))
    func_node = None
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "apply_settings":
            func_node = node
            break
    assert func_node is not None, "未在 core/store.py 中找到 apply_settings 函数"

    keys: set[str] = set()
    for node in ast.walk(func_node):
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.In):
            left = node.left
            right = node.comparators[0]
            if (
                isinstance(left, ast.Constant)
                and isinstance(left.value, str)
                and isinstance(right, ast.Name)
                and right.id == "payload"
            ):
                keys.add(left.value)
    return keys


def test_settings_schema_matches_apply_settings_keys_exactly():
    """核心防漂移门禁：settings_schema 键集合必须与 store.apply_settings 100% 一致。"""
    expected_keys = _extract_apply_settings_keys()
    assert len(expected_keys) >= 35

    schema_zh = store.settings_schema("zh", include_ui=True)
    schema_en = store.settings_schema("en", include_ui=True)

    zh_keys = [item["key"] for item in schema_zh["items"]]
    en_keys = [item["key"] for item in schema_en["items"]]
    assert len(zh_keys) == len(set(zh_keys)), "settings_schema 存在重复键名"
    assert set(zh_keys) == expected_keys, (
        f"settings_schema 与 apply_settings 不一致："
        f"缺少 {sorted(expected_keys - set(zh_keys))}，"
        f"多余 {sorted(set(zh_keys) - expected_keys)}"
    )
    assert set(en_keys) == expected_keys

    for item in schema_zh["items"]:
        assert item["category"]
        assert item["category_label"]
        assert item["type"]
        assert item["description"].strip()
        if item["type"] == "enum":
            assert item["default"] in item["choices"], f"{item['key']} 默认值不在合法枚举中"
        if item["type"] == "int" and "min" in item and "max" in item:
            assert item["min"] <= item["default"] <= item["max"], f"{item['key']} 默认值越界"
    for item in schema_en["items"]:
        assert item["description"].strip()


def test_settings_schema_filtering():
    full = store.settings_schema("zh", include_ui=True)
    no_ui = store.settings_schema("zh", include_ui=False)
    assert no_ui["total"] < full["total"]
    assert all(item["category"] != "ui" for item in no_ui["items"])

    safety = store.settings_schema("zh", category="safety", include_ui=True)
    assert {item["key"] for item in safety["items"]} == {
        "delete_blacklist",
        "cli_auto_approve_danger",
        "ai_gui_allow_danger",
        "safety_risk_prompt",
        "cli_confirm_timeout",
    }


def test_settings_schema_clamps_and_caches_default_scan_workers(monkeypatch: pytest.MonkeyPatch):
    """超过 128 核主机时默认线程数按上限收口，且重复查询只探测一次系统盘。"""
    from core import settings_schema, store_paths

    calls = 0

    def _fake_default_workers() -> int:
        nonlocal calls
        calls += 1
        return 256

    monkeypatch.setattr(settings_schema, "_DEFAULT_WORKERS_CACHE", None)
    monkeypatch.setattr(store_paths, "default_scan_workers", _fake_default_workers)

    s1 = store.settings_schema("zh", category="scan", include_ui=False)
    s2 = store.settings_schema("en", category="scan", include_ui=False)

    item1 = next(it for it in s1["items"] if it["key"] == "scan_workers")
    item2 = next(it for it in s2["items"] if it["key"] == "scan_workers")
    assert item1["default"] == 128
    assert item1["min"] <= item1["default"] <= item1["max"]
    assert item2["default"] == 128
    assert calls == 1


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    local_app = tmp_path / "local_app"
    local_app.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("LOCALAPPDATA", str(local_app))
    monkeypatch.setenv("WSMC_RUNTIME_FILE", str(tmp_path / "WhoShitsOnMyC.runtime.json"))
    monkeypatch.setenv("WSMC_INSTALL_FILE", str(tmp_path / "WhoShitsOnMyC.install.json"))
    monkeypatch.setattr(
        store.user_dirs,
        "open_current_user",
        lambda: store.user_dirs.CurrentUser(
            account="test_user",
            local_app_data=str(local_app),
            home_dir=str(tmp_path),
            public_dir=str(tmp_path),
        ),
    )
    monkeypatch.setattr(store, "_app_data_root", "")
    monkeypatch.setattr(store, "_storage_initialized", False)
    monkeypatch.setattr(store, "_storage_ok", False)
    monkeypatch.setattr(store, "_data_wiped", False)
    store.initialize_storage()
    yield tmp_path


def _post_json(port: int, path: str, body: dict, *, lang: str = "zh") -> tuple[int, dict]:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Wsmc-Source": "cli",
            "X-Wsmc-Lang": lang,
        },
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def test_backend_settings_schema_direct_during_long_task_and_bilingual(isolated_env: Path):
    """settings.schema 走直通模式：中英文正常返回、带当前值，且长任务运行期间不阻塞不报 BUSY。"""
    runtime_path = str(isolated_env / "WhoShitsOnMyC.runtime.json")
    svc = create_backend_service(
        runtime_file=runtime_path,
        enable_trigger_engine=False,
    )
    started = threading.Event()
    release = threading.Event()

    def _hold_long_task(_ctx, _args):
        started.set()
        release.wait(timeout=5.0)
        return {"ok": True}

    svc.scheduler.register("test.hold", MODE_LONG_TASK, _hold_long_task)
    port = svc.start()
    try:
        # 启动一个占位长任务，验证 settings.schema 在忙碌期间依然立即可查
        disp = svc.scheduler.dispatch("test.hold", {}, source="cli")
        assert disp["ok"] is True
        assert started.wait(timeout=2.0)

        st_zh, body_zh = _post_json(port, "/api/cmd/settings.schema", {"include_ui": False}, lang="zh")
        assert st_zh == 200
        assert body_zh["ok"] is True
        data_zh = body_zh["data"]
        assert data_zh["lang"] == "zh"
        assert data_zh["version"]
        assert all(it["category"] != "ui" for it in data_zh["items"])
        size_item = next(it for it in data_zh["items"] if it["key"] == "size_source")
        assert size_item["choices"] == ["actual", "logical"]
        assert size_item["current"] in ("actual", "logical")
        drives_item = next(it for it in data_zh["items"] if it["key"] == "drives")
        assert isinstance(drives_item.get("current", ""), str)

        st_en, body_en = _post_json(
            port,
            "/api/cmd/settings.schema",
            {"category": "safety", "include_ui": True},
            lang="en",
        )
        assert st_en == 200
        assert body_en["ok"] is True
        data_en = body_en["data"]
        assert data_en["lang"] == "en"
        assert {it["key"] for it in data_en["items"]} == {
            "delete_blacklist",
            "cli_auto_approve_danger",
            "ai_gui_allow_danger",
            "safety_risk_prompt",
            "cli_confirm_timeout",
        }
        assert "Safety" in data_en["categories"][0]["label"]
    finally:
        release.set()
        deadline = time.monotonic() + 3.0
        while not svc.scheduler.is_idle() and time.monotonic() < deadline:
            time.sleep(0.02)
        svc.stop()


def test_node_cli_help_config_and_schema_e2e(isolated_env: Path):
    """跨进程真联调：真实 Node wsmc CLI 连接真实 Python 后端拉取设置项说明。"""
    repo_root = Path(__file__).resolve().parent.parent
    cli_bin = repo_root / "packages" / "cli" / "bin" / "wsmc.js"
    runtime_path = str(isolated_env / "WhoShitsOnMyC.runtime.json")

    svc = create_backend_service(
        runtime_file=runtime_path,
        enable_trigger_engine=False,
    )
    svc.start()
    try:
        # 模拟用户已在桌面完成风险确认，再验证 help config set 动态展示完整设置项
        ack_res = svc.scheduler.dispatch("safety.ack", {"accepted": True, "dont_remind": False}, source="gui")
        assert ack_res["ok"] is True

        env = dict(os.environ)
        env["WSMC_RUNTIME_FILE"] = runtime_path

        # 1) wsmc help config set 动态展示后端真实 41 项设置
        proc_help = subprocess.run(
            ["node", str(cli_bin), "help", "config", "set"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
            check=False,
        )
        assert proc_help.returncode == 0, proc_help.stderr
        assert "size_source" in proc_help.stdout
        assert "cli_auto_approve_danger" in proc_help.stdout
        assert "ui_tree_guide" in proc_help.stdout

        # 2) wsmc config schema --json 返回完整真实 JSON
        proc_json = subprocess.run(
            ["node", str(cli_bin), "config", "schema", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
            check=False,
        )
        assert proc_json.returncode == 0, proc_json.stderr
        parsed = json.loads(proc_json.stdout)
        assert parsed["ok"] is True
        assert parsed["data"]["total"] == len(_extract_apply_settings_keys())
    finally:
        svc.stop()
