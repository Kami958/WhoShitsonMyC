"""新版 UI 配置持久化、YAML 边界、深拷贝回滚、双模标题栏与后端命令回归测试。"""

from __future__ import annotations

import pytest

from core import settings_schema, store


@pytest.fixture(autouse=True)
def _isolated_store(tmp_path):
    store.set_data_root_for_tests(str(tmp_path))
    store._reset_settings_in_memory(lang="zh")
    yield
    store._reset_settings_in_memory(lang="zh")


def test_ui_v2_defaults_and_apply_roundtrip():
    d = store.settings_dict()
    assert d["ui_version"] == "v2"
    assert d["ui_custom_titlebar"] is True
    assert d["ui_tree_style"] == "segmented"
    assert d["ui_tree_anim"] == "accordion"
    assert d["ui_reduce_motion"] is False
    assert d["ui_anim_speed"] == 1.0
    assert d["ui_colors"] == {}
    assert d["ui_presets"] == []
    assert store.get_ui_custom_titlebar() is True

    res = store.apply_settings(
        {
            "ui_version": "v2",
            "ui_custom_titlebar": False,
            "ui_tree_style": "card",
            "ui_tree_anim": "stagger",
            "ui_reduce_motion": True,
            "ui_anim_speed": 1.45,
            "ui_colors": {
                "accent": "#0EA5E9",
                "grow": "#ef4444",
                "radius": "round",
                "invalid": "not-a-color",
            },
        }
    )
    assert res["ui_custom_titlebar"] is False
    assert res["ui_tree_style"] == "card"
    assert res["ui_tree_anim"] == "stagger"
    assert res["ui_reduce_motion"] is True
    assert res["ui_anim_speed"] == 1.45
    assert res["ui_colors"] == {"accent": "#0ea5e9", "grow": "#ef4444", "radius": "round"}
    assert store.get_ui_custom_titlebar() is False

    # 从磁盘重载 settings.yaml 验证无损持久化
    store._reset_settings_in_memory(lang="zh")
    store.reload_settings_from_disk()
    reloaded = store.settings_dict()
    assert reloaded["ui_version"] == "v2"
    assert reloaded["ui_custom_titlebar"] is False
    assert reloaded["ui_tree_style"] == "card"
    assert reloaded["ui_tree_anim"] == "stagger"
    assert reloaded["ui_reduce_motion"] is True
    assert reloaded["ui_anim_speed"] == 1.45
    assert reloaded["ui_colors"] == {"accent": "#0ea5e9", "grow": "#ef4444", "radius": "round"}


def test_ui_anim_speed_non_finite_values():
    assert store._normalize_ui_anim_speed(float("nan")) == 1.0
    assert store._normalize_ui_anim_speed(float("inf")) == 1.0
    assert store._normalize_ui_anim_speed(float("-inf")) == 1.0
    assert store._normalize_ui_anim_speed(0.05) == 0.25
    assert store._normalize_ui_anim_speed(9.9) == 2.5


def test_ui_v1_fallback_disables_custom_titlebar_and_reset_restores():
    store.apply_settings({"ui_version": "v1", "ui_custom_titlebar": True})
    assert store.get_ui_version() == "v1"
    assert store.get_ui_custom_titlebar() is False

    reset = store.reset_settings_to_defaults(lang="zh")
    assert reset["ui_version"] == "v2"
    assert reset["ui_custom_titlebar"] is True
    assert reset["ui_tree_style"] == "segmented"
    assert reset["ui_tree_anim"] == "accordion"
    assert reset["ui_reduce_motion"] is False
    assert reset["ui_anim_speed"] == 1.0
    assert reset["ui_colors"] == {}
    assert reset["ui_presets"] == []


def test_ui_preset_special_chars_and_unicode_line_separators_roundtrip():
    tricky_name = '暗色"高对比"\\斜杠\u2028行分隔\u2029段落\x85控\r\n换行'
    long_id = "p_" + ("x" * 64)
    res = store.apply_settings(
        {
            "ui_reduce_motion": True,
            "ui_presets": [
                # 空名、空 id、非字典项应被清洗跳过
                "invalid",
                {"id": "p_empty_name", "name": "   \u2028\x85  ", "config": {}},
                {"id": "   ", "name": "无ID预设", "config": {}},
                {
                    "id": long_id,
                    "name": tricky_name,
                    "updated_at": -9,
                    "config": {
                        "theme": "dark",
                        "ui_version": "v2",
                        "ui_tree_style": "columns",
                        "ui_tree_anim": "none",
                        "ui_reduce_motion": True,
                        "ui_anim_speed": 0.5,
                        "ui_colors": {"accent": "#38bdf8", "bad": "zzz"},
                    },
                },
                # 重复 id 仅保留第一条
                {"id": long_id, "name": "重复应丢弃", "config": {"ui_tree_style": "segmented"}},
            ],
        }
    )
    presets = res["ui_presets"]
    assert res["ui_reduce_motion"] is True
    assert len(presets) == 1
    assert len(presets[0]["id"]) == 48
    assert presets[0]["updated_at"] == 0
    assert "\r" not in presets[0]["name"]
    assert "\n" not in presets[0]["name"]
    assert "\u2028" not in presets[0]["name"]
    assert "\u2029" not in presets[0]["name"]
    assert "\x85" not in presets[0]["name"]
    assert presets[0]["config"]["ui_colors"] == {"accent": "#38bdf8"}

    # 模拟重启从 YAML 重新解析，不得触发 malformed 清空
    store._reset_settings_in_memory(lang="zh")
    store.reload_settings_from_disk()
    reloaded = store.settings_dict()
    assert not reloaded.get("settings_recovered")
    assert reloaded["ui_reduce_motion"] is True
    assert len(reloaded["ui_presets"]) == 1
    assert reloaded["ui_presets"][0]["config"]["ui_colors"] == {"accent": "#38bdf8"}


def test_ui_write_failure_rollback_and_deepcopy_isolation(monkeypatch):
    res = store.apply_settings(
        {
            "ui_presets": [
                {
                    "id": "p_safe_base",
                    "name": "安全基线",
                    "updated_at": 100,
                    "config": {"ui_colors": {"accent": "#2563eb"}},
                }
            ]
        }
    )
    presets = res["ui_presets"]
    # 修改返回值内层嵌套字典绝不能污染全局内存
    presets[0]["config"]["ui_colors"]["accent"] = "#000000"
    assert store.settings_dict()["ui_presets"][0]["config"]["ui_colors"]["accent"] == "#2563eb"

    def _boom():
        raise OSError("disk full")

    monkeypatch.setattr(store, "_persist", _boom)

    apply_fail = store.apply_settings(
        {
            "ui_reduce_motion": True,
            "ui_presets": [{"id": "p_fail", "name": "失败预设", "config": {"ui_tree_style": "breadcrumb"}}],
        }
    )
    assert apply_fail.get("error") == "settings_write_failed"
    assert store.settings_dict()["ui_reduce_motion"] is False
    assert len(store.settings_dict()["ui_presets"]) == 1
    assert store.settings_dict()["ui_presets"][0]["id"] == "p_safe_base"

    # 单项 set_*、migrate_tool_panel_state 与 reset_settings_to_defaults 在落盘/备份异常时同样安全回滚
    with pytest.raises(OSError):
        store.set_scan_workers(16)
    assert store.get_scan_workers() == store.default_scan_workers()

    with pytest.raises(OSError):
        store.set_theme("dark")
    assert store.get_theme() == "light"

    with pytest.raises(OSError):
        store.set_lang("en")
    assert store.get_lang() == "zh"

    with pytest.raises(OSError):
        store.migrate_tool_panel_state(True, 500)
    assert store.has_explicit_tool_panel_open() is False
    assert store.get_tool_panel_open() is False

    def _backup_boom():
        raise OSError("backup failed")

    monkeypatch.setattr(store, "_ensure_corrupt_settings_backup", _backup_boom)
    with pytest.raises(OSError):
        store.reset_settings_to_defaults(lang="en")
    assert len(store.settings_dict()["ui_presets"]) == 1


def test_session_language_and_theme_fallback_when_persist_oserror(monkeypatch, tmp_path):
    """落盘抛 OSError 时，会话级 language/theme 仍应返回并应用新目标值。"""
    from app.api import Api
    from backend.service import BackendService
    from core import i18n

    store.set_lang("en")
    store.set_theme("light")
    i18n.set_lang("en")

    def _blocked() -> None:
        raise OSError("disk blocked")

    monkeypatch.setattr(store, "_persist", _blocked)

    # Api 入口：set_theme 保持 store 回滚，但本次会话返回新目标主题；set_language 保留会话语言
    api = Api()
    theme_res = api.set_theme("dark")
    assert theme_res["ok"] is True
    assert theme_res["theme"] == "dark"
    assert theme_res["resolved"] == "dark"
    assert store.get_theme() == "light"

    lang_res = api.set_language("zh")
    assert lang_res == {"ok": True, "lang": "zh"}
    assert store.get_lang() == "zh"
    assert i18n.get_lang() == "zh"

    # BackendService 入口：settings.set_theme 与 settings.set_language 行为一致
    store._lang = "en"
    i18n.set_lang("en")
    svc = BackendService(web_dir=str(tmp_path), enable_trigger_engine=False, enable_dir_watch=False)
    r_theme = svc.scheduler.dispatch("settings.set_theme", {"theme": "dark"})
    assert r_theme["ok"] is True
    assert r_theme["data"]["theme"] == "dark"
    assert r_theme["data"]["resolved"] == "dark"
    assert store.get_theme() == "light"

    r_lang = svc.scheduler.dispatch("settings.set_language", {"lang": "zh"})
    assert r_lang["ok"] is True
    assert r_lang["data"]["lang"] == "zh"
    assert store.get_lang() == "zh"
    assert i18n.get_lang() == "zh"


def test_settings_schema_contains_all_ui_v2_keys():
    schema = settings_schema.get_settings_schema("zh", include_ui=True)
    keys = {item["key"] for item in schema["items"]}
    expected = {
        "ui_version",
        "ui_custom_titlebar",
        "ui_tree_style",
        "ui_tree_anim",
        "ui_reduce_motion",
        "ui_anim_speed",
        "ui_colors",
        "ui_presets",
    }
    assert expected.issubset(keys)


def test_window_controls_api_validation_and_idempotency():
    from app.api import Api
    from app.native_webview import NativeWindow

    w_custom = NativeWindow(custom_titlebar=True)
    w_native = NativeWindow(custom_titlebar=False)
    assert w_custom._custom_titlebar is True
    assert w_native._custom_titlebar is False

    calls = []

    class _DummyWin:
        def __init__(self):
            self._custom_titlebar = True

        def set_custom_titlebar(self, v):
            calls.append(("ctb", v))
            self._custom_titlebar = v

        def set_background_color(self, c):
            calls.append(("bg", c))

        def minimize(self):
            calls.append(("min", True))

        def toggle_maximize(self):
            calls.append(("max", True))

        def request_close(self):
            calls.append(("close", True))

        def start_drag(self):
            calls.append(("drag", True))

        def is_maximized(self):
            return False

        def set_title(self, _t):
            pass

    api = Api()
    api._window = _DummyWin()

    # 幂等：当前已为 True，重复传 True 不触发冗余切换
    api.set_custom_titlebar(True)
    assert calls == []
    # 传入字符串 "false" 应准确解析为 False
    res = api.set_custom_titlebar("false")
    assert res["custom_titlebar"] is False
    assert ("ctb", False) in calls

    # 非法色值拒绝，合法色值放行
    assert api.set_window_bg_color("not-a-color")["ok"] is False
    assert api.set_window_bg_color("#0c0e12")["ok"] is True
    assert ("bg", "#0c0e12") in calls

    # 常规窗口操控与布尔解析同步
    assert api.window_minimize()["ok"] is True
    assert api.window_toggle_maximize()["ok"] is True
    assert api.window_start_drag()["ok"] is True
    assert api.window_close()["ok"] is True
    assert api.window_is_maximized()["maximized"] is False
    assert api.sync_window_chrome({"custom_titlebar": "true", "bg_color": "#ffffff"})["ok"] is True


def test_backend_service_ui_v2_handlers(tmp_path):
    from app.api import Api
    from backend.service import BackendService

    # 3 条已废弃的实时写盘通道已彻底移除
    for removed in ("set_ui_reduce_motion", "save_ui_preset", "delete_ui_preset"):
        assert not hasattr(store, removed)
        assert not hasattr(Api, removed)

    svc = BackendService(web_dir=str(tmp_path), enable_trigger_engine=False, enable_dir_watch=False)
    for removed_cmd in (
        "settings.set_ui_reduce_motion",
        "settings.save_ui_preset",
        "settings.delete_ui_preset",
    ):
        dispatched = svc.scheduler.dispatch(removed_cmd, {})
        assert dispatched["ok"] is False

    # 改为通过事务式 settings.apply 统一提交 ui_reduce_motion 与 ui_presets
    r1 = svc.scheduler.dispatch(
        "settings.apply",
        {
            "ui_reduce_motion": True,
            "ui_presets": [
                {
                    "id": "p_test_1",
                    "name": "测试预设",
                    "updated_at": 1730000000,
                    "config": {"ui_tree_style": "spotlight"},
                }
            ],
        },
    )
    assert r1["ok"] is True
    assert r1["data"]["ui_reduce_motion"] is True
    assert len(r1["data"]["ui_presets"]) == 1
    assert r1["data"]["ui_presets"][0]["id"] == "p_test_1"

    r2 = svc.scheduler.dispatch(
        "settings.apply",
        {"ui_reduce_motion": False, "ui_presets": []},
    )
    assert r2["ok"] is True
    assert r2["data"]["ui_reduce_motion"] is False
    assert r2["data"]["ui_presets"] == []


def test_ui_preset_limit_truncates_at_twenty_and_preserves_valid_head():
    raw_presets = [
        {"id": "", "name": "无效空ID", "config": {"ui_tree_style": "breadcrumb"}},
        {"id": "p_blank_name", "name": "   ", "config": {"ui_tree_style": "breadcrumb"}},
    ]
    for i in range(25):
        raw_presets.append(
            {
                "id": f"p_lim_{i}",
                "name": f"预设_{i}",
                "updated_at": 1730000000 + i,
                "config": {"ui_tree_style": "card"},
            }
        )

    res = store.apply_settings({"ui_presets": raw_presets})
    names = [p["name"] for p in res["ui_presets"]]
    assert len(names) == 20
    assert names == [f"预设_{i}" for i in range(20)]
    assert "预设_20" not in names

    store._reset_settings_in_memory(lang="zh")
    store.reload_settings_from_disk()
    reloaded_names = [p["name"] for p in store.settings_dict()["ui_presets"]]
    assert reloaded_names == [f"预设_{i}" for i in range(20)]


def test_ui_settings_concurrent_writes_and_rollback_consistency(monkeypatch):
    import threading

    errors: list[BaseException] = []

    def _worker_apply(idx: int) -> None:
        try:
            store.apply_settings(
                {
                    "ui_reduce_motion": idx % 2 == 0,
                    "ui_anim_speed": 1.25 if idx % 2 == 0 else 0.75,
                    "ui_presets": [
                        {
                            "id": f"p_c_{idx}",
                            "name": f"并发_{idx}",
                            "config": {"ui_tree_style": "segmented"},
                        }
                    ],
                }
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def _worker_setter(idx: int) -> None:
        try:
            store.set_theme("dark" if idx % 2 == 0 else "light")
            store.set_scan_workers(2 + (idx % 4))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_worker_apply, args=(i,)) for i in range(8)]
    threads += [threading.Thread(target=_worker_setter, args=(i,)) for i in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=15)

    assert not errors
    # 磁盘重载与内存快照保持严格一致且无损坏
    mem_snap = store.settings_dict()
    store._reset_settings_in_memory(lang="zh")
    store.reload_settings_from_disk()
    reloaded = store.settings_dict()
    assert not reloaded.get("settings_recovered")
    assert reloaded["ui_reduce_motion"] == mem_snap["ui_reduce_motion"]
    assert reloaded["ui_presets"] == mem_snap["ui_presets"]
    assert reloaded["theme"] == mem_snap["theme"]
    assert reloaded["scan_workers"] == mem_snap["scan_workers"]

    # 并发回滚一致性：apply_settings 写盘耗时且最终失败回滚，绝不能覆写并发成功的 set_scan_workers / set_theme
    store.apply_settings({"scan_workers": 4, "theme": "light", "ui_reduce_motion": False})
    orig_persist = store._persist
    entered_persist = threading.Event()
    release_persist = threading.Event()
    fail_mode = {"active": True}

    def _controlled_persist() -> None:
        if fail_mode["active"]:
            fail_mode["active"] = False
            entered_persist.set()
            release_persist.wait(timeout=5.0)
            raise OSError("simulated persist failure")
        orig_persist()

    monkeypatch.setattr(store, "_persist", _controlled_persist)

    apply_result: dict = {}

    def _run_failing_apply() -> None:
        apply_result.update(
            store.apply_settings({"scan_workers": 9, "theme": "dark", "ui_reduce_motion": True})
        )

    def _run_concurrent_setter() -> None:
        assert entered_persist.wait(timeout=5.0)
        store.set_scan_workers(7)
        store.set_theme("dark")

    t_apply = threading.Thread(target=_run_failing_apply)
    t_set = threading.Thread(target=_run_concurrent_setter)
    t_apply.start()
    t_set.start()
    # 短暂等待确保 t_set 在等待锁期间，不会抢在失败回滚前被插队
    import time

    time.sleep(0.05)
    release_persist.set()
    t_apply.join(timeout=5.0)
    t_set.join(timeout=5.0)

    assert apply_result.get("error") == "settings_write_failed"
    # 失败的 apply_settings 回滚完毕后，后继成功的 set_scan_workers(7) 与 set_theme("dark") 生效且不被覆写
    assert store.get_scan_workers() == 7
    assert store.get_theme() == "dark"
    assert store.settings_dict()["ui_reduce_motion"] is False
    store._reset_settings_in_memory(lang="zh")
    store.reload_settings_from_disk()
    assert store.get_scan_workers() == 7
    assert store.get_theme() == "dark"


def test_static_asset_v2_fallback_when_web_v2_missing(tmp_path):
    from backend.events import EventHub
    from backend.scheduler import BackendScheduler
    from backend.server import BackendHttpServer

    web_dir = tmp_path / "web"
    web_dir.mkdir()
    (web_dir / "index.html").write_text("<html>classic-v1</html>", encoding="utf-8")
    (web_dir / "app.js").write_text("console.log('v1');", encoding="utf-8")

    # 1) 非缓存直读磁盘：缺失 web_v2/ 时 /v2/* 回落到 web/
    hub1 = EventHub()
    srv = BackendHttpServer(
        scheduler=BackendScheduler(hub1),
        hub=hub1,
        web_dir=str(web_dir),
        runtime_file=str(tmp_path / "rt1.json"),
        cache_static=False,
    )
    hit_idx = srv.read_static_asset("/v2/index.html")
    assert hit_idx is not None and b"classic-v1" in hit_idx[0]
    hit_root = srv.read_static_asset("/v2")
    assert hit_root is not None and b"classic-v1" in hit_root[0]
    hit_js = srv.read_static_asset("/v2/app.js")
    assert hit_js is not None and b"v1" in hit_js[0]

    # 2) 静态缓存模式（模拟打包态）：同样安全回落到 web/
    hub2 = EventHub()
    srv_cached = BackendHttpServer(
        scheduler=BackendScheduler(hub2),
        hub=hub2,
        web_dir=str(web_dir),
        runtime_file=str(tmp_path / "rt2.json"),
        cache_static=True,
    )
    srv_cached.start()
    try:
        cached_idx = srv_cached.read_static_asset("/v2/index.html")
        assert cached_idx is not None and b"classic-v1" in cached_idx[0]
        cached_js = srv_cached.read_static_asset("/v2/app.js")
        assert cached_js is not None and b"v1" in cached_js[0]
    finally:
        srv_cached.stop(close_gui=False)

    # 3) 当 web_v2/index.html 存在时，不串目录回落到 web/
    web_v2_dir = tmp_path / "web_v2"
    web_v2_dir.mkdir()
    (web_v2_dir / "index.html").write_text("<html>modern-v2</html>", encoding="utf-8")
    hub3 = EventHub()
    srv_both = BackendHttpServer(
        scheduler=BackendScheduler(hub3),
        hub=hub3,
        web_dir=str(web_dir),
        runtime_file=str(tmp_path / "rt3.json"),
        cache_static=False,
    )
    v2_idx = srv_both.read_static_asset("/v2/index.html")
    assert v2_idx is not None and b"modern-v2" in v2_idx[0]
    assert srv_both.read_static_asset("/v2/app.js") is None


def test_static_asset_shared_routes_and_traversal_guard(tmp_path):
    """/shared/* 在缓存/非缓存模式正常返回公共业务脚本与 MIME，阻拦路径穿越，缺目录安全返回 404/None。"""
    import urllib.error
    import urllib.request
    from backend.events import EventHub
    from backend.scheduler import BackendScheduler
    from backend.server import BackendHttpServer

    web_dir = tmp_path / "web"
    web_dir.mkdir()
    (web_dir / "index.html").write_text("<html>v1</html>", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("top-secret", encoding="utf-8")

    # 1) 裁剪环境缺少 web_shared 目录时安全返回 None，不影响服务启动
    hub_missing = EventHub()
    srv_missing = BackendHttpServer(
        scheduler=BackendScheduler(hub_missing),
        hub=hub_missing,
        web_dir=str(web_dir),
        runtime_file=str(tmp_path / "rt_missing.json"),
        cache_static=False,
    )
    assert srv_missing.read_static_asset("/shared/js/state.js") is None

    # 2) 创建 web_shared 后分别验证非缓存模式与缓存模式（含真实 HTTP 请求与路径穿越）
    shared_js = tmp_path / "web_shared" / "js"
    shared_js.mkdir(parents=True)
    (shared_js / "state.js").write_text("const state = { ok: true };\n", encoding="utf-8")

    for cached in (False, True):
        hub = EventHub()
        srv = BackendHttpServer(
            scheduler=BackendScheduler(hub),
            hub=hub,
            web_dir=str(web_dir),
            runtime_file=str(tmp_path / f"rt_{int(cached)}.json"),
            cache_static=cached,
        )
        port = srv.start()
        try:
            hit_clean = srv.read_static_asset("/shared/js/state.js")
            assert hit_clean is not None
            assert b"const state = { ok: true };" in hit_clean[0]
            assert "application/javascript" in hit_clean[1]

            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/shared/js/state.js?v=2.0", timeout=3.0
            ) as resp:
                assert resp.status == 200
                assert "application/javascript" in str(resp.headers.get("Content-Type") or "")
                assert b"const state = { ok: true };" in resp.read()

            # 路径穿越与非法路径必须被拒绝（404 / None）
            for bad_url in (
                "/shared/../secret.txt",
                "/shared/..%2fsecret.txt",
                "/shared/..\\secret.txt",
                "/shared/",
            ):
                assert srv.read_static_asset(bad_url) is None
                with pytest.raises(urllib.error.HTTPError) as exc_info:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}{bad_url}", timeout=3.0)
                assert exc_info.value.code == 404
        finally:
            srv.stop(close_gui=False)


def test_apply_settings_commits_ui_presets_transactional_roundtrip():
    # 模拟设置页草稿在点击「完成」时通过 apply_settings 一次性提交新增、更新与删除
    draft_presets = [
        {
            "id": "p_draft00001",
            "name": "事务预设A",
            "updated_at": 1730000001,
            "config": {
                "theme": "dark",
                "ui_version": "v2",
                "ui_custom_titlebar": True,
                "ui_tree_style": "columns",
                "ui_tree_anim": "stagger",
                "ui_reduce_motion": False,
                "ui_anim_speed": 1.25,
                "ui_colors": {"accent": "#0ea5e9", "radius": "round"},
            },
        },
        {
            "id": "p_draft00002",
            "name": "事务预设B",
            "updated_at": 1730000002,
            "config": {"theme": "light", "ui_tree_style": "segmented"},
        },
    ]
    res = store.apply_settings({"ui_presets": draft_presets})
    assert [p["name"] for p in res["ui_presets"]] == ["事务预设A", "事务预设B"]

    # 重启重载验证完整持久化
    store._reset_settings_in_memory(lang="zh")
    store.reload_settings_from_disk()
    reloaded = store.settings_dict()
    assert not reloaded.get("settings_recovered")
    assert len(reloaded["ui_presets"]) == 2
    assert reloaded["ui_presets"][0]["config"]["ui_tree_style"] == "columns"
    assert reloaded["ui_presets"][0]["config"]["ui_colors"] == {"accent": "#0ea5e9", "radius": "round"}

    # 模拟设置页删掉所有预设并点「完成」统一落盘
    res_empty = store.apply_settings({"ui_presets": []})
    assert res_empty["ui_presets"] == []
    store._reset_settings_in_memory(lang="zh")
    store.reload_settings_from_disk()
    assert store.settings_dict()["ui_presets"] == []


def test_ui_tree_style_semantic_values_and_invalid_fallback():
    for val in ("segmented", "card", "breadcrumb", "spotlight", "columns", "legacy"):
        assert store._normalize_ui_tree_style(val) == val
        assert store._normalize_ui_tree_style(f"  {val.upper()}  ") == val

    for bad in ("", None, "A", "B", "C", "D", "E", "unknown"):
        assert store._normalize_ui_tree_style(bad) == "segmented"

    schema = settings_schema.get_settings_schema("zh", include_ui=True)
    style_spec = next(item for item in schema["items"] if item["key"] == "ui_tree_style")
    assert style_spec["default"] == "segmented"
    assert style_spec["choices"] == ["segmented", "card", "breadcrumb", "spotlight", "columns", "legacy"]


def test_load_settings_rewrites_invalid_ui_tree_style_to_disk(monkeypatch):
    """加载 settings.yaml 时若 ui_tree_style 或预设内风格值非法/残留旧值，重置为 segmented 并自动写回磁盘。"""
    import json
    import os

    cfg = store.settings_path()
    os.makedirs(os.path.dirname(cfg), exist_ok=True)

    # 1) 顶层 ui.ui_tree_style 残留旧值 B + 预设内含非法值 Z -> 重载后内存与磁盘均自动修复为 segmented
    bad_presets = json.dumps(
        [{"id": "p1", "name": "旧预设", "config": {"theme": "dark", "ui_tree_style": "Z"}}],
        ensure_ascii=False,
    )
    with open(cfg, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(
            'wsmc_version: "1.2.5"\n'
            "common:\n"
            "  lang: zh\n"
            "ui:\n"
            "  ui_version: v2\n"
            "  ui_tree_style: B\n"
            f'  ui_presets: "{bad_presets.replace(chr(34), chr(92) + chr(34))}"\n'
        )

    store._ui_tree_style = "card"
    store.reload_settings_from_disk()
    assert store.settings_dict()["ui_tree_style"] == "segmented"
    assert store.settings_dict()["ui_presets"][0]["config"]["ui_tree_style"] == "segmented"

    disk_text = open(cfg, "r", encoding="utf-8").read()
    assert "ui_tree_style: segmented" in disk_text
    assert '\\"ui_tree_style\\":\\"segmented\\"' in disk_text

    # 2) 仅预设内 ui_tree_style 非法（顶层正常为 card）时同样触发写回修复
    bad_presets_only = json.dumps(
        [{"id": "p2", "name": "仅预设坏值", "config": {"ui_tree_style": "A"}}],
        ensure_ascii=False,
    )
    with open(cfg, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(
            'wsmc_version: "1.2.5"\n'
            "common:\n"
            "  lang: zh\n"
            "ui:\n"
            "  ui_version: v2\n"
            "  ui_tree_style: card\n"
            f'  ui_presets: "{bad_presets_only.replace(chr(34), chr(92) + chr(34))}"\n'
        )
    store.reload_settings_from_disk()
    assert store.settings_dict()["ui_tree_style"] == "card"
    assert store.settings_dict()["ui_presets"][0]["config"]["ui_tree_style"] == "segmented"
    disk_text2 = open(cfg, "r", encoding="utf-8").read()
    assert "ui_tree_style: card" in disk_text2
    assert '\\"ui_tree_style\\":\\"segmented\\"' in disk_text2

    # 3) 写回遇 OSError 时安全捕获不崩启动，且内存仍保持回退后的 segmented
    with open(cfg, "w", encoding="utf-8", newline="\n") as fh:
        fh.write('wsmc_version: "1.2.5"\ncommon:\n  lang: zh\nui:\n  ui_tree_style: bad_val\n')

    monkeypatch.setattr(store, "_persist", lambda: (_ for _ in ()).throw(OSError("read-only")))
    store._ui_tree_style = "card"
    store.reload_settings_from_disk()
    assert store.settings_dict()["ui_tree_style"] == "segmented"


def test_native_webview_wndproc_helpers_and_shell32_cache(monkeypatch):
    import ctypes
    import os
    from types import SimpleNamespace
    from app import native_webview as nwv

    if os.name != "nt":
        pytest.skip("Win32 only")

    win = nwv.NativeWindow(custom_titlebar=True)
    # _resize_border_pad 收窄在 2~3px 之间，兼顾缩放热区与视觉无缝
    for dpi, expected in ((96, 2), (120, 2), (144, 3), (192, 3)):
        win._dpi = dpi
        assert win._resize_border_pad() == expected

    # _init_win32_libs 缓存 shell32；若加载 shell32 失败则优雅降级为 None
    real_windll = ctypes.WinDLL
    calls: list[str] = []

    def _failing_shell32(name: str, *args, **kwargs):
        calls.append(name)
        if name.lower() == "shell32":
            raise OSError("shell32 missing")
        return real_windll(name, *args, **kwargs)

    monkeypatch.setattr(ctypes, "WinDLL", _failing_shell32)
    win._init_win32_libs()
    assert win._shell32 is None
    assert "shell32" in calls

    # 恢复正常 WinDLL 后 _init_win32_libs 缓存 shell32 及 SHAppBarMessage
    monkeypatch.setattr(ctypes, "WinDLL", real_windll)
    win._init_win32_libs()
    assert win._shell32 is not None

    # 验证 _handle_nccalcsize 使用缓存的 _shell32 而不再调用 ctypes.WinDLL("shell32")
    windll_calls_after: list[str] = []
    monkeypatch.setattr(
        ctypes,
        "WinDLL",
        lambda name, *a, **kw: windll_calls_after.append(name),
    )

    class _FakeShell32:
        def SHAppBarMessage(self, msg, pabd):
            abd = ctypes.cast(pabd, ctypes.POINTER(nwv._APPBARDATA)).contents
            if msg == nwv._ABM_GETSTATE:
                return nwv._ABS_AUTOHIDE
            if msg == nwv._ABM_GETTASKBARPOS:
                abd.uEdge = nwv._ABE_BOTTOM
                abd.rc = nwv._RECT(0, 1040, 1920, 1080)
                return 1
            return 0

    class _FakeU32:
        def IsZoomed(self, _hwnd):
            return 1

        def MonitorFromRect(self, _rc, _flags):
            return 101

        def MonitorFromWindow(self, _hwnd, _flags):
            return 101

        def GetMonitorInfoW(self, _hmon, pmi):
            mi = ctypes.cast(pmi, ctypes.POINTER(nwv._MONITORINFO)).contents
            mi.rcMonitor = nwv._RECT(0, 0, 1920, 1080)
            mi.rcWork = nwv._RECT(0, 0, 1920, 1080)
            return 1

        def GetWindowRect(self, _hwnd, prc):
            rc = ctypes.cast(prc, ctypes.POINTER(nwv._RECT)).contents
            rc.left, rc.top, rc.right, rc.bottom = 100, 100, 900, 700
            return 1

        def DefWindowProcW(self, _h, _m, _w, _l):
            return 999

    win._u32 = _FakeU32()
    win._shell32 = _FakeShell32()
    win._dpi = 96
    nc = nwv._NCCALCSIZE_PARAMS()
    nc.rgrc[0] = nwv._RECT(0, 0, 1920, 1080)
    assert win._handle_nccalcsize(1, 1, ctypes.addressof(nc)) == 0
    assert nc.rgrc[0].bottom == 1079
    assert windll_calls_after == []

    # 验证非最大化时 _handle_nchittest 四边热区命中
    win._u32 = SimpleNamespace(
        IsZoomed=lambda _h: 0,
        GetWindowRect=_FakeU32().GetWindowRect,
        DefWindowProcW=_FakeU32().DefWindowProcW,
    )
    lp_top_left = (101 & 0xFFFF) | ((101 & 0xFFFF) << 16)
    assert win._handle_nchittest(1, nwv._WM_NCHITTEST, 0, lp_top_left) == nwv._HTTOPLEFT
    lp_center = (500 & 0xFFFF) | ((400 & 0xFFFF) << 16)
    assert win._handle_nchittest(1, nwv._WM_NCHITTEST, 0, lp_center) == 999


def test_snapshot_order_and_sort_routes_and_path_remap(tmp_path):
    """snapshots.set_order / snapshots.set_sort 路由、Api 包装与移夹/重命名/删夹路径映射。"""
    from app.api import Api
    from backend.service import BackendService
    from core.models import Entry, SnapshotMeta
    from core.snapshot import write_snapshot

    snap_dir = tmp_path / "snaps"
    snap_dir.mkdir()
    store.set_snapshot_dir(str(snap_dir))

    def _mk_snap(p):
        write_snapshot(
            str(p),
            r"C:\\",
            [Entry(id=1, parent_id=None, name="", size=100, is_dir=True)],
            SnapshotMeta(root=r"C:\\", scanned_at=100.0, total_size=100),
        )
        return str(p)

    p1 = _mk_snap(snap_dir / "s1.db")
    p2 = _mk_snap(snap_dir / "s2.db")
    p3 = _mk_snap(snap_dir / "s3.db")

    # 1) schema 校验包含新字段
    schema_keys = {it["key"] for it in settings_schema.get_settings_schema("zh")["items"]}
    assert {"snapshot_order", "snapshot_sort"}.issubset(schema_keys)

    # 2) BackendService 路由测试
    svc = BackendService(web_dir=str(tmp_path), enable_trigger_engine=False, enable_dir_watch=False)
    r_sort = svc.scheduler.dispatch("snapshots.set_sort", {"mode": "name-desc"})
    assert r_sort["ok"] is True
    assert r_sort["data"] == {"ok": True, "snapshot_sort": "name-desc"}

    r_sort_bad = svc.scheduler.dispatch("snapshots.set_sort", {"mode": "unknown"})
    assert r_sort_bad["ok"] is True
    assert r_sort_bad["data"] == {"ok": True, "snapshot_sort": "time-desc"}

    r_order = svc.scheduler.dispatch(
        "snapshots.set_order",
        {"paths": [p3, p1, p2, p1], "sort_mode": "manual"},
    )
    assert r_order["ok"] is True
    assert r_order["data"] == {
        "ok": True,
        "snapshot_order": [p3, p1, p2],
        "snapshot_sort": "manual",
    }

    # sort_mode 为 None 时仅更新顺序，保留原有 snapshot_sort
    r_order_keep = svc.scheduler.dispatch(
        "snapshots.set_order",
        {"paths": [p2, p3, p1], "sort_mode": None},
    )
    assert r_order_keep["ok"] is True
    assert r_order_keep["data"] == {
        "ok": True,
        "snapshot_order": [p2, p3, p1],
        "snapshot_sort": "manual",
    }

    # 3) Api 包装测试
    api = Api()
    api_sort = api.set_snapshot_sort("time-asc")
    assert api_sort == {"ok": True, "snapshot_sort": "time-asc"}
    api_order = api.set_snapshot_order([p1, p2, p3], "manual")
    assert api_order == {
        "ok": True,
        "snapshot_order": [p1, p2, p3],
        "snapshot_sort": "manual",
    }

    # 4) 移动快照到文件夹 + 重命名文件夹 + 移出文件夹，snapshot_order 与 pinned_snapshots 同步映射
    store.set_pinned_snapshots([p2])
    assert svc.scheduler.dispatch("snapshots.create_folder", {"name": "work"})["ok"] is True
    r_mv = svc.scheduler.dispatch("snapshots.move_to_folder", {"path": p2, "folder": "work"})
    assert r_mv["ok"] is True
    p2_in_work = r_mv["data"]["path"]
    assert store.get_snapshot_order() == [p1, p2_in_work, p3]
    assert store.get_pinned_snapshots() == [p2_in_work]

    r_ren = svc.scheduler.dispatch(
        "snapshots.rename_folder", {"old_name": "work", "new_name": "archive"}
    )
    assert r_ren["ok"] is True
    p2_in_archive = str(snap_dir / "archive" / "s2.db")
    assert store.get_snapshot_order() == [p1, p2_in_archive, p3]
    assert store.get_pinned_snapshots() == [p2_in_archive]

    # 从磁盘重读确认已落盘
    store._reset_settings_in_memory(lang="zh")
    store.reload_settings_from_disk()
    assert store.get_snapshot_order() == [p1, p2_in_archive, p3]
    assert store.get_snapshot_sort() == "manual"

    # 删除文件夹（move_out=True 含同名冲突重命名）
    p2_dup = _mk_snap(snap_dir / "s2.db")
    assert p2_dup == p2
    r_del_mv = svc.scheduler.dispatch(
        "snapshots.delete_folder", {"name": "archive", "move_out": True}
    )
    assert r_del_mv["ok"] is True
    renamed_list = r_del_mv["data"]["renamed"]
    assert len(renamed_list) == 1
    p2_renamed = str(snap_dir / renamed_list[0]["to"])
    assert store.get_snapshot_order() == [p1, p2_renamed, p3]

    # 删除单个快照会从顺序列表移除
    r_del_one = svc.scheduler.dispatch(
        "snapshots.delete", {"path": p3, "permanent": True}
    )
    assert r_del_one["ok"] is True
    assert store.get_snapshot_order() == [p1, p2_renamed]

    # 强制删除非空文件夹会移除夹内快照路径
    assert svc.scheduler.dispatch("snapshots.create_folder", {"name": "trash"})["ok"] is True
    r_mv2 = svc.scheduler.dispatch(
        "snapshots.move_to_folder", {"path": p1, "folder": "trash"}
    )
    assert r_mv2["ok"] is True
    r_del_force = svc.scheduler.dispatch(
        "snapshots.delete_folder", {"name": "trash", "force": True, "permanent": True}
    )
    assert r_del_force["ok"] is True
    assert store.get_snapshot_order() == [p2_renamed]


def test_settings_search_dom_and_cross_tab_filtering():
    """双端设置页必须包含搜索框（带 data-ignore-dirty），且跨页签搜索与清除逻辑正常。"""
    import pathlib
    import shutil
    import subprocess

    repo_root = pathlib.Path(__file__).resolve().parents[1]
    for rel in ("web_v2/index.html", "web/index.html"):
        html = (repo_root / rel).read_text(encoding="utf-8")
        assert 'id="settingsSearchInput"' in html
        assert 'data-ignore-dirty="1"' in html
        assert 'id="settingsSearchBar"' in html
        assert 'id="settingsSearchEmpty"' in html
        assert 'id="copyAiSetupPromptBtn"' in html
    assert 'data-help="safetyGuard"' in (repo_root / "web_v2/index.html").read_text(encoding="utf-8")

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not found")

    script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const root = process.env.WSMC_REPO_ROOT;
const i18nSrc = fs.readFileSync(path.join(root, "web_shared/js/i18n.js"), "utf8");
const appSrc = fs.readFileSync(path.join(root, "web_shared/js/app.js"), "utf8");
const startMarker = "// ---- 设置页跨页签实时搜索（双 UI 壳共用） ----";
const endMarker = "// 首屏即按浏览器语言渲染静态文案";
const searchBlock = appSrc.slice(appSrc.indexOf(startMarker), appSrc.indexOf(endMarker));
assert.ok(searchBlock.length > 200, "未能抽取设置搜索代码块");

function mkText(val) {
  return {
    nodeType: 3,
    nodeValue: String(val || ""),
    get textContent() { return this.nodeValue; },
    set textContent(v) { this.nodeValue = String(v || ""); },
    parentNode: null,
    parentElement: null,
  };
}

function mkEl(opts = {}) {
  const classes = new Set(opts.classes || []);
  const attrs = Object.assign({}, opts.attrs || {});
  const el = {
    nodeType: 1,
    id: opts.id || "",
    tagName: (opts.tag || "DIV").toUpperCase(),
    value: opts.value || "",
    dataset: Object.assign({}, opts.dataset || {}),
    childNodes: [],
    parentNode: null,
    parentElement: null,
    scrollTop: 0,
    _listeners: new Map(),
    get children() { return el.childNodes.filter((n) => n.nodeType === 1); },
    get className() { return Array.from(classes).join(" "); },
    set className(v) {
      classes.clear();
      String(v || "").split(/\s+/).filter(Boolean).forEach((c) => classes.add(c));
    },
    get textContent() {
      return el.childNodes.map((n) => (n.nodeType === 3 ? n.nodeValue : n.textContent)).join("");
    },
    set textContent(v) {
      el.childNodes.forEach((n) => { n.parentNode = null; n.parentElement = null; });
      el.childNodes = [];
      const s = String(v == null ? "" : v);
      if (s) el.appendChild(mkText(s));
    },
    classList: {
      add: (...cs) => cs.forEach((c) => classes.add(c)),
      remove: (...cs) => cs.forEach((c) => classes.delete(c)),
      contains: (c) => classes.has(c),
      toggle: (c, f) => {
        if (f === undefined) {
          if (classes.has(c)) { classes.delete(c); return false; }
          classes.add(c); return true;
        }
        if (f) classes.add(c); else classes.delete(c);
        return !!f;
      },
    },
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    setAttribute: (k, v) => { attrs[k] = String(v); },
    removeAttribute: (k) => { delete attrs[k]; },
    addEventListener: (ev, fn) => {
      if (!el._listeners.has(ev)) el._listeners.set(ev, []);
      el._listeners.get(ev).push(fn);
    },
    focus: () => {},
    appendChild(child) {
      if (child.nodeType === 11) {
        for (const ch of Array.from(child.childNodes)) el.appendChild(ch);
        child.childNodes = [];
        return child;
      }
      child.parentNode = el;
      child.parentElement = el;
      el.childNodes.push(child);
      return child;
    },
    insertBefore(child, ref) {
      if (child.nodeType === 11) {
        for (const ch of Array.from(child.childNodes)) el.insertBefore(ch, ref);
        child.childNodes = [];
        return child;
      }
      child.parentNode = el;
      child.parentElement = el;
      const idx = ref ? el.childNodes.indexOf(ref) : -1;
      if (idx >= 0) el.childNodes.splice(idx, 0, child);
      else el.childNodes.push(child);
      return child;
    },
    replaceChild(newChild, oldChild) {
      const idx = el.childNodes.indexOf(oldChild);
      if (idx >= 0) {
        oldChild.parentNode = null;
        oldChild.parentElement = null;
        newChild.parentNode = el;
        newChild.parentElement = el;
        el.childNodes.splice(idx, 1, newChild);
      }
      return oldChild;
    },
    removeChild(child) {
      const idx = el.childNodes.indexOf(child);
      if (idx >= 0) {
        child.parentNode = null;
        child.parentElement = null;
        el.childNodes.splice(idx, 1);
      }
      return child;
    },
    normalize() {
      const merged = [];
      for (const n of el.childNodes) {
        if (n.nodeType === 3 && merged.length && merged[merged.length - 1].nodeType === 3) {
          merged[merged.length - 1].nodeValue += n.nodeValue;
        } else {
          merged.push(n);
        }
      }
      el.childNodes = merged;
    },
    remove() {
      if (el.parentNode) el.parentNode.removeChild(el);
    },
    get firstChild() { return el.childNodes[0] || null; },
    querySelectorAll(sel) {
      const parts = sel.split(",").map((s) => s.trim());
      const out = [];
      const matchOne = (node, p, directOnly) => {
        if (node.nodeType !== 1) return false;
        if (directOnly && node.parentElement !== el) return false;
        if (p === "[title]") return node.getAttribute("title") !== null;
        if (p === "[data-search-keywords]") return node.getAttribute("data-search-keywords") !== null;
        if (p === "[id]") return !!node.id;
        if (p === "[name]") return node.getAttribute("name") !== null;
        if (p.startsWith("#")) return node.id === p.slice(1);
        const attrM = p.match(/^([^[]*)\[([^=\]]+)(?:="([^"]*)")?\]$/);
        if (attrM) {
          const [, base, aname, aval] = attrM;
          if (base && !matchOne(node, base, directOnly)) return false;
          const got = node.getAttribute(aname);
          return aval !== undefined ? got === aval : got !== null;
        }
        const tagCls = p.match(/^([a-zA-Z0-9_-]+)?((?:\.[a-zA-Z0-9_-]+)*)$/);
        if (tagCls) {
          const [, tagName, clsStr] = tagCls;
          if (tagName && node.tagName !== tagName.toUpperCase()) return false;
          const cls = (clsStr || "").split(".").filter(Boolean);
          return (!!tagName || cls.length > 0) && cls.every((c) => node.classList.contains(c));
        }
        return false;
      };
      const walk = (rootNode) => {
        for (const ch of rootNode.children) {
          for (const p of parts) {
            const directOnly = p.startsWith(":scope >");
            const clean = directOnly ? p.replace(/^:scope\s*>\s*/, "") : p;
            if (matchOne(ch, clean, directOnly)) {
              out.push(ch);
              break;
            }
          }
          walk(ch);
        }
      };
      walk(el);
      return out;
    },
    querySelector(sel) { return el.querySelectorAll(sel)[0] || null; },
  };
  if (opts.text) el.appendChild(mkText(opts.text));
  return el;
}

const overlay = mkEl({ id: "settingsOverlay" });
const card = mkEl({ classes: ["settings-card"] });
overlay.appendChild(card);

const searchInput = mkEl({ id: "settingsSearchInput", tag: "INPUT", dataset: { ignoreDirty: "1" } });
const searchClear = mkEl({ id: "settingsSearchClear", tag: "BUTTON", classes: ["hidden"] });
const searchBar = mkEl({ id: "settingsSearchBar", classes: ["hidden"] });
const searchSummary = mkEl({ id: "settingsSearchSummary" });
const searchEmpty = mkEl({ id: "settingsSearchEmpty", classes: ["hidden"] });
const searchEmptyText = mkEl({ id: "settingsSearchEmptyText" });
const searchBody = mkEl({ classes: ["settings-body"] });
card.appendChild(searchBody);

const tabs = [
  mkEl({ classes: ["settings-tab", "active"], attrs: { "data-settings-tab": "general" }, text: "通用" }),
  mkEl({ classes: ["settings-tab"], attrs: { "data-settings-tab": "perf" }, text: "性能" }),
  mkEl({ classes: ["settings-tab"], attrs: { "data-settings-tab": "ui" }, text: "界面" }),
  mkEl({ classes: ["settings-tab"], attrs: { "data-settings-tab": "log" }, text: "调试" }),
];
tabs.forEach((tb) => card.appendChild(tb));

const paneGeneral = mkEl({ classes: ["settings-pane", "active"], attrs: { "data-settings-pane": "general" } });
const grpScan = mkEl({ classes: ["rd-set-group-title"], text: "扫描与搜索" });
const itemMft = mkEl({ classes: ["rd-set-item"] });
itemMft.appendChild(mkEl({ tag: "SPAN", text: "尝试 MFT 扫描 读取主文件表" }));
itemMft.appendChild(mkEl({ id: "mftChk", tag: "INPUT" }));
const grpSafety = mkEl({ classes: ["rd-set-group-title"], text: "安全与保护" });
const itemWl = mkEl({ classes: ["rd-set-item"] });
itemWl.appendChild(mkEl({ tag: "SPAN", text: "删除白名单保护规则 支持前缀、精确与正则" }));
itemWl.appendChild(mkEl({ id: "blacklistPath", tag: "INPUT" }));
paneGeneral.appendChild(grpScan);
paneGeneral.appendChild(itemMft);
paneGeneral.appendChild(grpSafety);
paneGeneral.appendChild(itemWl);

const panePerf = mkEl({ classes: ["settings-pane", "hidden"], attrs: { "data-settings-pane": "perf" } });
const perfBody = mkEl({ classes: ["perf-body"] });
perfBody.appendChild(mkEl({ tag: "SPAN", text: "盘符 MFT 读取线程数 目录遍历线程数" }));
perfBody.appendChild(mkEl({ id: "perfMft", tag: "INPUT" }));
// 隐藏的“快速应用”子面板里含“设置”字样，但未展开时不应导致搜“设置”误命中性能页
const perfCopyHidden = mkEl({ id: "perfCopyPanel", classes: ["mft-proc-panel", "hidden"] });
perfCopyHidden.appendChild(mkEl({ tag: "P", text: "应用只改本次设置，保存后才生效。" }));
perfBody.appendChild(perfCopyHidden);
panePerf.appendChild(perfBody);

const paneUi = mkEl({ classes: ["settings-pane", "hidden"], attrs: { "data-settings-pane": "ui" } });
const itemVer = mkEl({ classes: ["rd-set-item"] });
itemVer.appendChild(mkEl({ tag: "SPAN", text: "界面版本 切换新版现代界面与经典旧版界面" }));
itemVer.appendChild(mkEl({ id: "uiVersionSel", tag: "SELECT" }));
const itemTheme = mkEl({ classes: ["rd-set-item"] });
itemTheme.appendChild(mkEl({ tag: "SPAN", text: "主题 深色 浅色 跟随系统" }));
itemTheme.appendChild(mkEl({ id: "uiThemeSel", tag: "SELECT" }));
paneUi.appendChild(itemVer);
paneUi.appendChild(itemTheme);

const paneLog = mkEl({ classes: ["settings-pane", "hidden"], attrs: { "data-settings-pane": "log" } });
paneLog.appendChild(mkEl({ tag: "SPAN", text: "日志等级 路径脱敏 打开开发者工具" }));
paneLog.appendChild(mkEl({ id: "devToolsChk", tag: "INPUT" }));

const panes = [paneGeneral, panePerf, paneUi, paneLog];
panes.forEach((p) => searchBody.appendChild(p));

const byId = new Map([
  ["settingsOverlay", overlay],
  ["settingsSearchInput", searchInput],
  ["settingsSearchClear", searchClear],
  ["settingsSearchBar", searchBar],
  ["settingsSearchSummary", searchSummary],
  ["settingsSearchEmpty", searchEmpty],
  ["settingsSearchEmptyText", searchEmptyText],
]);

let lastSwitchedTab = "general";
let perfSynced = 0;
let logRefreshed = 0;

const ctx = {
  LANG: "zh",
  state: { _settings: { exe_path: "D:\\Tools\\wsmc-v1.2.5.exe" } },
  $: (s) => (s.startsWith("#") ? byId.get(s.slice(1)) || null : null),
  document: {
    createElement: (tag) => mkEl({ tag }),
    createTextNode: (v) => mkText(v),
    createDocumentFragment: () => ({ nodeType: 11, childNodes: [], appendChild(c) { this.childNodes.push(c); return c; } }),
    querySelector: (sel) => {
      if (sel.startsWith("#settingsOverlay ")) return overlay.querySelector(sel.replace("#settingsOverlay ", ""));
      return null;
    },
    querySelectorAll: (sel) => {
      if (sel.startsWith("#settingsOverlay ")) return overlay.querySelectorAll(sel.replace("#settingsOverlay ", ""));
      return [];
    },
  },
  requestAnimationFrame: (fn) => fn(),
  switchSettingsTab: (tab) => {
    lastSwitchedTab = tab;
    tabs.forEach((b) => b.classList.toggle("active", b.getAttribute("data-settings-tab") === tab));
    panes.forEach((p) => {
      const on = p.getAttribute("data-settings-pane") === tab;
      p.classList.toggle("hidden", !on);
      p.classList.toggle("active", on);
    });
    if (tab === "perf") perfSynced += 1;
    if (tab === "log") logRefreshed += 1;
    if (typeof ctx.syncSettingsSearchActivePane === "function") ctx.syncSettingsSearchActivePane();
  },
  _perfSync: () => { perfSynced += 1; },
  refreshLogView: () => { logRefreshed += 1; },
  console,
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(i18nSrc, ctx);
vm.runInContext(searchBlock, ctx);

// 1) 跨页签别名搜索 "theme"：自动切到界面页，仅显示界面页且仅露出主题项
ctx.applySettingsSearch("theme");
assert.equal(ctx.hasActiveSettingsSearch(), true);
assert.equal(card.classList.contains("is-searching"), true);
assert.equal(lastSwitchedTab, "ui");
assert.equal(paneUi.classList.contains("hidden"), false);
assert.equal(paneGeneral.classList.contains("hidden"), true);
assert.equal(itemTheme.classList.contains("settings-search-hide"), false);
assert.equal(itemVer.classList.contains("settings-search-hide"), true);
assert.equal(searchBar.classList.contains("hidden"), false);
assert.equal(searchEmpty.classList.contains("hidden"), true);
assert.equal(tabs[2].getAttribute("data-search-hit"), "(1)");
assert.equal(tabs[0].classList.contains("is-search-dim"), true);

// 2) 多页签同时命中 "MFT"（通用 + 性能）：仅展示一个激活页签，点击性能页签保持搜索词切换展示且高亮 MFT
ctx.switchSettingsTab("general");
ctx.applySettingsSearch("MFT");
assert.equal(tabs[0].getAttribute("data-search-hit"), "(1)");
assert.equal(tabs[1].getAttribute("data-search-hit"), "(1)");
assert.equal(paneGeneral.classList.contains("hidden"), false);
assert.equal(panePerf.classList.contains("hidden"), true, "不应把所有命中页签摊在一页");
const mftMarks = itemMft.querySelectorAll("mark.settings-search-hit");
assert.equal(mftMarks.length, 1);
assert.equal(mftMarks[0].textContent, "MFT");

// 点击性能页签：保持搜索词，改显示性能页、隐藏通用页并重绘性能图
ctx.switchSettingsTab("perf");
assert.equal(ctx.hasActiveSettingsSearch(), true);
assert.equal(paneGeneral.classList.contains("hidden"), true);
assert.equal(panePerf.classList.contains("hidden"), false);
assert.ok(perfSynced >= 1);
assert.equal(perfBody.querySelectorAll("mark.settings-search-hit").length, 1);

// 点击无命中的调试页签：显示“当前页签无匹配”提示，保留顶部统计条
ctx.switchSettingsTab("log");
assert.equal(paneLog.classList.contains("hidden"), true);
assert.equal(searchBar.classList.contains("hidden"), false);
assert.equal(searchEmpty.classList.contains("hidden"), false);

// 3) 多词 AND 搜索 "白名单 正则"：自动切回通用页、首个可见分组带 is-search-first、双词均高亮
ctx.applySettingsSearch("白名单 正则");
assert.equal(lastSwitchedTab, "general");
assert.equal(paneGeneral.classList.contains("hidden"), false);
assert.equal(itemWl.classList.contains("settings-search-hide"), false);
assert.equal(itemMft.classList.contains("settings-search-hide"), true);
assert.equal(grpSafety.classList.contains("settings-search-hide"), false);
assert.equal(grpSafety.classList.contains("is-search-first"), true);
assert.equal(grpScan.classList.contains("settings-search-hide"), true);
const wlMarks = itemWl.querySelectorAll("mark.settings-search-hit").map((m) => m.textContent);
assert.deepEqual(wlMarks, ["白名单", "正则"]);

// 4) 隐藏的动态子面板（如 #perfCopyPanel）里的“设置”字样绝不误命中性能页
ctx.applySettingsSearch("设置");
assert.equal(tabs[1].getAttribute("data-search-hit"), null, "隐藏的快速应用面板不应导致搜‘设置’误命中性能页");

// 5) 空命中展示空态
ctx.applySettingsSearch("不存在的设置词xyz");
assert.equal(searchBar.classList.contains("hidden"), true);
assert.equal(searchEmpty.classList.contains("hidden"), false);
assert.ok(searchEmptyText.textContent.includes("不存在的设置词xyz"));

// 5) 清除搜索：所有 mark 无损还原为纯文本节点，恢复搜索前页签
ctx.clearSettingsSearch({ restoreTab: true });
assert.equal(ctx.hasActiveSettingsSearch(), false);
assert.equal(card.classList.contains("is-searching"), false);
assert.equal(overlay.querySelectorAll("mark.settings-search-hit").length, 0);
assert.equal(itemWl.textContent, "删除白名单保护规则 支持前缀、精确与正则");
assert.equal(grpSafety.classList.contains("is-search-first"), false);
assert.equal(searchEmpty.classList.contains("hidden"), true);
assert.equal(tabs[2].getAttribute("data-search-hit"), null);

// 6) AI 配置指令生成：带本机 exe_path 与无 exe_path 兜底
const pWithExe = ctx.buildAiSetupPrompt();
assert.ok(pWithExe.includes("npm install -g whoshitsonmyc"));
assert.ok(pWithExe.includes("D:\\Tools\\wsmc-v1.2.5.exe"));
ctx.state._settings.exe_path = "";
const pNoExe = ctx.buildAiSetupPrompt();
assert.ok(pNoExe.includes("npm install -g whoshitsonmyc"));
assert.ok(!pNoExe.includes("D:\\Tools\\wsmc-v1.2.5.exe"));

console.log("SETTINGS_SEARCH_OK");
"""
    import os

    env = dict(os.environ)
    env["WSMC_REPO_ROOT"] = str(repo_root)
    proc = subprocess.run(
        [node_bin, "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=20,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "SETTINGS_SEARCH_OK" in proc.stdout

