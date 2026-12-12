"""里程碑 3 验收测试（TDD）：单进程内将 GUI 切换至唯一后端 HTTP + SSE。

覆盖：
1. 后端补全的全部业务动作（含拆分的目录校验/切换、配置单写权、对比与迁移、设置应用分流）。
2. app.py 启动改由唯一后端托管静态页并加载 http://127.0.0.1:<port>/，退出自动停服清理。
3. 前端薄适配层与事件总线（取代 __onPyEvent 覆写链）在 Node.js 沙箱下的契约与语法校验。
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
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
    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# 1. 后端补全业务动作（拆分复合弹窗后端部分、单写权、设置自动分流、快照读元信息）
# ---------------------------------------------------------------------------


def test_backend_service_extended_actions_for_gui_migration(tmp_path, monkeypatch):
    from core import store
    from core.scanner import scan_to_snapshot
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
        runtime_file=str(tmp_path / "rt.json"),
    )
    svc.start()
    try:
        # 1) 静态托管首页可直接加载并包含 backend_client.js，且 /shared/* 路由在非缓存模式返回 200
        with urllib.request.urlopen(f"http://127.0.0.1:{svc.port}/", timeout=3.0) as resp:
            html = resp.read().decode("utf-8")
            assert resp.status == 200
            assert "/shared/js/backend_client.js" in html

        with urllib.request.urlopen(
            f"http://127.0.0.1:{svc.port}/shared/js/backend_client.js", timeout=3.0
        ) as resp_js:
            assert resp_js.status == 200
            assert "application/javascript" in str(resp_js.headers.get("Content-Type") or "")
            assert b"createBackendApiProxy" in resp_js.read()

        # 2) probe_snapshot_dir 仅校验可写性，不落盘修改设置
        cand = tmp_path / "custom_snaps"
        cand.mkdir()
        st, body = _http_json(
            svc.port, "POST", "/api/cmd/settings.probe_snapshot_dir", {"path": str(cand)}
        )
        assert st == 200 and body["ok"] is True
        assert os.path.normcase(body["data"]["path"]) == os.path.normcase(str(cand))
        assert store.get_snapshot_dir_configured() == ""

        # 3) set_snapshot_dir 正式写入并生效
        st, body = _http_json(
            svc.port, "POST", "/api/cmd/settings.set_snapshot_dir", {"path": str(cand)}
        )
        assert st == 200 and body["ok"] is True
        assert os.path.normcase(store.get_snapshot_dir_configured()) == os.path.normcase(str(cand))

        # 4) read_snapshot_infos 读取快照摘要
        sample_root = tmp_path / "root"
        sample_root.mkdir()
        (sample_root / "a.txt").write_text("hi", encoding="utf-8")
        snap_db = str(cand / "snap1.db")
        scan_to_snapshot(str(sample_root), snap_db, no_mft=True)

        st, body = _http_json(
            svc.port, "POST", "/api/cmd/snapshots.read_infos", {"paths": [snap_db]}
        )
        assert st == 200 and body["ok"] is True
        assert len(body["data"]["items"]) == 1
        assert body["data"]["items"][0]["file_count"] == 1

        # 5) 配置单写权：工具侧栏宽度与展开状态经后端落盘
        st, body = _http_json(
            svc.port,
            "POST",
            "/api/cmd/settings.sync_tool_panel_state",
            {"open": True, "width": 360},
        )
        assert st == 200 and body["ok"] is True
        assert body["data"]["open"] is True
        assert body["data"]["width"] == 360

        # 6) 迁移前置校验、未完成迁移列表与反查状态均走后端
        st, body = _http_json(svc.port, "POST", "/api/cmd/migrate.list_incomplete", {})
        assert st == 200 and body["ok"] is True and isinstance(body["data"]["entries"], list)

        st, body = _http_json(svc.port, "POST", "/api/cmd/linkfind.status", {})
        assert st == 200 and body["ok"] is True and body["data"]["state"] == "idle"
    finally:
        svc.stop()


# ---------------------------------------------------------------------------
# 2. app.py 启动加载后端托管的 http://127.0.0.1:<port>/ 地址，退出时停服
# ---------------------------------------------------------------------------


def test_app_entry_boots_backend_and_loads_http_url(tmp_path, monkeypatch):
    from core import store
    from tests.test_entry_smoke import _FakeWebview, _load_entry

    entry = _load_entry()
    monkeypatch.setenv("TEMP", str(tmp_path))
    monkeypatch.setenv("TMP", str(tmp_path))
    rt_file = tmp_path / "entry_rt.json"
    monkeypatch.setenv("WSMC_RUNTIME_FILE", str(rt_file))

    fake_webview = _FakeWebview()
    monkeypatch.setattr(entry, "webview", fake_webview)
    monkeypatch.setattr(entry, "sweep_stale_webview_storage", lambda: 0)
    monkeypatch.setattr(entry, "_wire_bundled_webview2", lambda: True)
    monkeypatch.setattr(entry, "_acquire_single_instance", lambda: True)
    monkeypatch.setattr(entry, "_activate_existing_window", lambda: True)
    monkeypatch.setattr(entry, "_start_temp_sweep", lambda: None)
    monkeypatch.setattr(store, "get_temp_cleanup", lambda: False)

    entry.main()

    assert len(fake_webview.created) == 1
    win = fake_webview.created[0]
    url = str(win.kwargs.get("url") or "")
    assert url.startswith("http://127.0.0.1:")
    assert "/v2/index.html?theme=" in url
    assert "&ui=v2" in url
    # 不再依赖 pywebview 自己开 Bottle 端口


def test_app_entry_loads_v1_url_when_configured(tmp_path, monkeypatch):
    from core import store
    from tests.test_entry_smoke import _FakeWebview, _load_entry

    entry = _load_entry()
    monkeypatch.setenv("TEMP", str(tmp_path))
    monkeypatch.setenv("TMP", str(tmp_path))
    rt_file = tmp_path / "entry_rt_v1.json"
    monkeypatch.setenv("WSMC_RUNTIME_FILE", str(rt_file))

    fake_webview = _FakeWebview()
    monkeypatch.setattr(entry, "webview", fake_webview)
    monkeypatch.setattr(entry, "sweep_stale_webview_storage", lambda: 0)
    monkeypatch.setattr(entry, "_wire_bundled_webview2", lambda: True)
    monkeypatch.setattr(entry, "_acquire_single_instance", lambda: True)
    monkeypatch.setattr(entry, "_activate_existing_window", lambda: True)
    monkeypatch.setattr(entry, "_start_temp_sweep", lambda: None)
    monkeypatch.setattr(store, "get_temp_cleanup", lambda: False)
    monkeypatch.setattr(store, "get_ui_version", lambda: "v1")

    entry.main()

    assert len(fake_webview.created) == 1
    url = str(fake_webview.created[0].kwargs.get("url") or "")
    assert url.startswith("http://127.0.0.1:")
    assert "/?theme=" in url
    assert "&ui=v1" in url
    assert "http_port" not in fake_webview.started[0]
    # main() 退出后后端已停止并清理运行时状态文件
    assert not rt_file.exists()


# ---------------------------------------------------------------------------
# 3. 前端薄适配层与事件总线（Node.js 沙箱验证零语法错误、无覆写链、方法全覆盖）
# ---------------------------------------------------------------------------


def test_frontend_backend_client_adapter_and_event_bus():
    client_js = REPO_ROOT / "web_shared" / "js" / "backend_client.js"
    assert client_js.is_file(), "缺少前端公共后端适配层 web_shared/js/backend_client.js"

    # 校验全部改动后的前端 JS 语法正确
    check_targets = [
        REPO_ROOT / "web_shared" / "js" / "backend_client.js",
        REPO_ROOT / "web_shared" / "js" / "app.js",
        REPO_ROOT / "web_shared" / "js" / "i18n.js",
        REPO_ROOT / "web" / "js" / "scan.js",
        REPO_ROOT / "web" / "js" / "settings.js",
        REPO_ROOT / "web" / "js" / "util.js",
    ]
    for p in check_targets:
        r = subprocess.run(["node", "--check", str(p)], capture_output=True, text=True)
        assert r.returncode == 0, f"{p.name} 语法错误: {r.stderr}"

    # 校验 settings.js 不再直接覆写 window.__onPyEvent
    settings_src = (REPO_ROOT / "web" / "js" / "settings.js").read_text(encoding="utf-8")
    assert "window.__onPyEvent =" not in settings_src

    # 在 Node 沙箱内实测 wsmcEvents.on/off/emit 与 createBackendApiProxy 路由解包
    probe = r"""
const fs = require('fs');
const vm = require('vm');
const calls = [];
const localCalls = [];
const sandbox = {
  window: {},
  document: {},
  LANG: 'zh',
  console,
  EventSource: function(url) { this.url = url; this.addEventListener = () => {}; this.close = () => {}; },
  fetch: async (url, opts) => {
    calls.push({ url, method: opts.method, body: JSON.parse(opts.body || '{}'), headers: opts.headers });
    if (url === '/api/cmd/snapshots.list') {
      return { ok: true, status: 200, json: async () => ({ ok: true, api_version: 1, data: [{ path: 'a.db' }] }) };
    }
    if (url === '/api/cmd/settings.set_snapshot_dir') {
      return { ok: true, status: 200, json: async () => ({ ok: true, api_version: 1, data: { ok: true, snapshot_dir: 'D:\\Snaps' } }) };
    }
    if (url === '/api/cmd/snapshots.delete') {
      return { ok: false, status: 409, json: async () => ({ ok: false, api_version: 1, error: { code: 'BUSY', message: 'busy now' } }) };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true, api_version: 1, data: { ok: true } }) };
  },
};
sandbox.window = sandbox;
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), sandbox);

(async () => {
  // 1) 事件总线支持多监听与安全注销，绝不互相覆盖
  const log = [];
  const h1 = (ev, p) => log.push('h1:' + ev);
  const h2 = (ev, p) => log.push('h2:' + ev);
  sandbox.wsmcEvents.on(h1);
  sandbox.wsmcEvents.on(h2);
  sandbox.__onPyEvent('ping', {});
  sandbox.wsmcEvents.off(h1);
  sandbox.__onPyEvent('pong', {});
  if (JSON.stringify(log) !== JSON.stringify(['h1:ping', 'h2:ping', 'h2:pong'])) {
    throw new Error('event bus mismatch: ' + JSON.stringify(log));
  }

  // 2) 薄适配层路由与解包 + 复合弹窗拆分（choose_snapshot_dir -> choose_folder + settings.set_snapshot_dir）
  const localBridge = {
    choose_folder: async () => { localCalls.push('choose_folder'); return { path: 'D:\\Snaps' }; },
    sync_window_chrome: async (opts) => { localCalls.push(['sync_window_chrome', opts]); return { ok: true }; },
  };
  const api = sandbox.createBackendApiProxy(localBridge);

  const snaps = await api.list_snapshots();
  if (!Array.isArray(snaps) || snaps[0].path !== 'a.db') throw new Error('list_snapshots failed');

  const chosen = await api.choose_snapshot_dir();
  if (!chosen.ok || chosen.snapshot_dir !== 'D:\\Snaps') throw new Error('choose_snapshot_dir failed');
  if (localCalls[0] !== 'choose_folder') throw new Error('choose_folder not called');

  const errRes = await api.delete_snapshot('x.db', false);
  if (errRes.error !== 'busy now' || errRes.code !== 'BUSY') throw new Error('error envelope unwrap failed');

  await api.cancel_scan();
  if (!calls.some(c => c.url === '/api/control/cancel')) throw new Error('cancel_scan must hit /api/control/cancel');

  console.log('OK');
})().catch((e) => { console.error(e); process.exit(1); });
"""
    r = subprocess.run(["node", "-e", probe, str(client_js)], capture_output=True, text=True)
    assert r.returncode == 0, f"Node 沙箱校验失败: {r.stderr}\n{r.stdout}"
    assert "OK" in r.stdout
