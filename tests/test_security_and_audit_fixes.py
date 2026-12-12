"""全仓安全审计与稳定性修复专项回归测试（覆盖 H1/H2/H3/M4/M6/M7/L1-L4）。"""

from __future__ import annotations

import http.client
import json
import os
import struct
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest


def _raw_http(
    port: int,
    method: str,
    path: str,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = {"Content-Type": "application/json"} if method != "GET" else {}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=data,
        headers=req_headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


# ---- H1: 本地 HTTP/SSE 凭据鉴权与门禁防绕过 --------------------------------


def test_h1_spoofed_or_missing_source_cannot_bypass_cli_guards(tmp_path: Path):
    """未持 X-Wsmc-Token 时无论省略头还是伪造 X-Wsmc-Source=gui/schedule，均必须归入受限外部域。"""
    from backend.service import create_backend_service
    from core import store

    store.set_safety_risk_prompt(False)
    store.set_cli_auto_approve_danger(False)

    svc = create_backend_service(
        runtime_file=str(tmp_path / "rt_h1.json"),
        enable_trigger_engine=False,
        danger_confirmer=lambda _req: "cancelled",
    )
    port = svc.start()
    try:
        for spoof_headers in (
            {},
            {"X-Wsmc-Source": "gui"},
            {"X-Wsmc-Source": "schedule"},
            {"X-Wsmc-Source": "gui", "X-Wsmc-Token": "wrong-token"},
        ):
            # 禁止伪造 safety.ack 与 gui.reply
            st, body = _raw_http(port, "POST", "/api/cmd/safety.ack", {"accepted": True}, spoof_headers)
            assert st == 403 and body["error"]["code"] == "FORBIDDEN"

            st, body = _raw_http(port, "POST", "/api/cmd/gui.reply", {"req_id": "x", "result": {}}, spoof_headers)
            assert st == 403 and body["error"]["code"] == "FORBIDDEN"

            # 禁止开启 cli_auto_approve_danger / ai_gui_allow_danger / 关闭 safety_risk_prompt
            for bad_payload in (
                {"cli_auto_approve_danger": True},
                {"ai_gui_allow_danger": True},
                {"safety_risk_prompt": False},
            ):
                st, body = _raw_http(port, "POST", "/api/cmd/settings.apply", bad_payload, spoof_headers)
                assert st == 403 and body["error"]["code"] == "FORBIDDEN"

            # settings.reset 必须落入高危确认守卫
            st, body = _raw_http(port, "POST", "/api/cmd/settings.reset", {}, spoof_headers)
            assert st == 403 and body["error"]["code"] == "USER_CANCELLED"

            # 禁止外部进程携带 force=true 强行中止任务并关停后端
            st, body = _raw_http(port, "POST", "/api/control/shutdown", {"force": True}, spoof_headers)
            assert st == 403 and body["error"]["code"] == "FORBIDDEN"

        # 未持有效 token 连 /api/events?client=gui 必须降级为 generic，不计入 gui 订阅者
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", "/api/events?client=gui")
            resp = conn.getresponse()
            assert resp.status == 200
            time.sleep(0.05)
            assert svc.hub.gui_subscriber_count() == 0
        finally:
            conn.close()

        # 携带合法桌面凭据时 SSE 计入 gui，且桌面端配置修改放行
        conn_ok = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn_ok.request("GET", f"/api/events?client=gui&token={svc.gui_token}")
            resp_ok = conn_ok.getresponse()
            assert resp_ok.status == 200
            time.sleep(0.05)
            assert svc.hub.gui_subscriber_count() == 1
        finally:
            conn_ok.close()

        valid_gui = {"X-Wsmc-Source": "gui", "X-Wsmc-Token": svc.gui_token}
        st, body = _raw_http(port, "POST", "/api/cmd/settings.apply", {"cli_auto_approve_danger": True}, valid_gui)
        assert st == 200 and body["data"]["cli_auto_approve_danger"] is True
    finally:
        svc.stop()


# ---- H2 & M7: 还原并发监听、remigrate/restore 事务日志与外层回滚清理 ----------


def test_h2_migrate_journal_supports_remigrate_and_restore_recovery(tmp_path: Path, monkeypatch):
    """remigrate 与 restore 切换临界窗口日志必须能通过 migrate_journal.recover 完整恢复。"""
    from core import fs_migrate, migrate_journal

    monkeypatch.setattr(migrate_journal, "_path", lambda: str(tmp_path / "journal.json"))

    # 1) remigrate 崩溃恢复：重建指向旧目标的 junction
    relinked: list[tuple[str, str]] = []
    monkeypatch.setattr(fs_migrate, "_create_junction", lambda target, link: relinked.append((target, link)))

    link_path = tmp_path / "old_link"
    old_target = tmp_path / "old_target"
    new_dst = tmp_path / "new_dst"
    old_target.mkdir()
    new_dst.mkdir()

    eid1 = migrate_journal.begin_switch(str(link_path), str(old_target), str(new_dst), kind="remigrate")
    assert len(migrate_journal.pending_entries()) == 1
    res1 = migrate_journal.recover(eid1, action="restore")
    assert res1["ok"] is True
    assert relinked == [(str(old_target), str(link_path))]
    assert migrate_journal.pending_entries() == []

    # 2) restore 崩溃恢复：优先将已校验临时目录 temp 改名回原路径
    restore_link = tmp_path / "restored_dir"
    temp_dir = tmp_path / ".restore-restored_dir"
    temp_dir.mkdir()
    (temp_dir / "keep.txt").write_text("ok", encoding="utf-8")
    target_dir = tmp_path / "remote_target"
    target_dir.mkdir()

    eid2 = migrate_journal.begin_switch(str(restore_link), str(temp_dir), str(target_dir), kind="restore")
    res2 = migrate_journal.recover(eid2, action="restore")
    assert res2["ok"] is True
    assert (restore_link / "keep.txt").read_text(encoding="utf-8") == "ok"
    assert migrate_journal.pending_entries() == []


def test_h2_restore_link_keeps_target_when_settle_not_quiet_and_guards_linklost(
    tmp_path: Path, monkeypatch
):
    """restore_link 在收尾未静默时不得删 target；改名与回建均失败时保留 temp 与事务日志并报 linklost。"""
    import _winapi
    from core import fs_migrate as fm, migrate_journal, migrate_links

    if os.name != "nt":
        pytest.skip("Windows only")

    monkeypatch.setattr(migrate_journal, "_path", lambda: str(tmp_path / "journal.json"))
    monkeypatch.setattr(migrate_links, "_registry_path", lambda: str(tmp_path / "links.json"))

    # 场景 A：_settle 返回 quiet=False 时，绝不可清理 target
    recycled: list[str] = []
    monkeypatch.setattr(fm.fs_delete, "delete_guarded", lambda p, **kw: recycled.append(p))
    monkeypatch.setattr(fm, "_settle", lambda *a, **k: {"synced": 0, "quiet": False})

    link1 = tmp_path / "link1"
    target1 = tmp_path / "target1"
    target1.mkdir()
    (target1 / "a.bin").write_bytes(b"abc")
    _winapi.CreateJunction(str(target1), str(link1))
    fm.register_link(str(link1), str(target1), "", files=1, bytes_=3)

    res = fm.restore_link(str(link1))
    assert res["ok"] is True
    assert res["settled"] is False
    assert res["recycled_target"] == ""
    assert str(target1) not in recycled

    # 场景 B：os.rename(temp, link) 失败且回建链接也失败时，保留 temp 与日志并抛 linklost
    link2 = tmp_path / "link2"
    target2 = tmp_path / "target2"
    target2.mkdir()
    (target2 / "b.bin").write_bytes(b"xyz")
    _winapi.CreateJunction(str(target2), str(link2))
    fm.register_link(str(link2), str(target2), "", files=1, bytes_=3)

    orig_rename = os.rename
    monkeypatch.setattr(
        os,
        "rename",
        lambda src, dst: (_ for _ in ()).throw(OSError("rename failed"))
        if os.path.normcase(dst) == os.path.normcase(str(link2))
        else orig_rename(src, dst),
    )
    monkeypatch.setattr(fm, "_restore_link_to", lambda *_a, **_k: False)

    with pytest.raises(fm.MigrateError) as ei:
        fm.restore_link(str(link2))
    assert str(ei.value.message).startswith("linklost:")
    pending = migrate_journal.pending_entries()
    assert len(pending) == 1 and pending[0]["kind"] == "restore"
    assert os.path.isdir(pending[0]["aside"]), "回滚失败时必须保留临时还原目录供启动恢复"


# ---- H3: MFT 压缩非驻留 $DATA 0x40..0x47 截断边界防越界 ----------------------


def test_h3_mft_compressed_nonresident_truncated_header_does_not_crash():
    """压缩标志非驻留 $DATA 属性长度仅 0x40 字节且位于记录尾部时，不得越界读取或抛 struct.error。"""
    from core.mft.parse import ATTR_DATA, ATTR_FILE_NAME, parse_record

    # 构造最小合法 MFT 记录：文件头(0x38) + $FILE_NAME(0x50) + 压缩非驻留 $DATA(仅 0x40 字节，恰至记录尾)
    rec_size = 0x38 + 0x50 + 0x40
    buf = bytearray(rec_size)
    buf[0:4] = b"FILE"
    struct.pack_into("<H", buf, 0x04, 0x30)  # usa_off
    struct.pack_into("<H", buf, 0x06, 1)     # usa_cnt (无扇区需要修补)
    struct.pack_into("<H", buf, 0x14, 0x38)  # first_attr_off
    struct.pack_into("<H", buf, 0x16, 0x0001)  # FLAG_IN_USE
    struct.pack_into("<I", buf, 0x18, rec_size)  # used_size

    # $FILE_NAME 属性 (off = 0x38, len = 0x50)
    fn_off = 0x38
    name_utf16 = "t.bin".encode("utf-16-le")
    fn_content_len = 0x42 + len(name_utf16)
    struct.pack_into("<IIBBHHH", buf, fn_off, ATTR_FILE_NAME, 0x50, 0, 0, 0, 0, 0)
    struct.pack_into("<IH", buf, fn_off + 0x10, fn_content_len, 0x18)
    c_off = fn_off + 0x18
    struct.pack_into("<Q", buf, c_off + 0x00, 5)  # parent_frn = root
    buf[c_off + 0x40] = len("t.bin")
    buf[c_off + 0x41] = 1  # Win32 namespace
    buf[c_off + 0x42 : c_off + 0x42 + len(name_utf16)] = name_utf16

    # 压缩非驻留 $DATA 属性 (off = 0x88, len = 0x40，无 0x48 扩展压缩大小字段且紧贴缓冲区尾)
    d_off = 0x88
    struct.pack_into("<IIBBHHH", buf, d_off, ATTR_DATA, 0x40, 1, 0, 0, 0x0001, 0)
    struct.pack_into("<Q", buf, d_off + 0x10, 0)     # lowest_vcn = 0
    struct.pack_into("<q", buf, d_off + 0x28, 8192)  # alloc_size
    struct.pack_into("<q", buf, d_off + 0x30, 4096)  # data_size

    # 修复前会直接在 off + 0x40 越界抛出 struct.error
    parsed = parse_record(memoryview(buf), 100)
    assert parsed is not None
    assert parsed.data_size == 4096
    assert parsed.actual_size == 8192


# ---- M4 / M6 / L3: 重启防清缓存、ETW 并发停机保护与长路径删除探测 ------------


def test_m4_restart_app_sets_and_reverts_skip_storage_cleanup(monkeypatch):
    """restart_app 启动前必须通知 NativeWindow 跳过退出清缓存，拉起失败回滚时复位。"""
    from app import bootstrap as bs_mod
    from app.api.misc import MiscMixin

    flags: list[bool] = []

    class _StubWin:
        def set_skip_storage_cleanup(self, skip: bool) -> None:
            flags.append(bool(skip))

        def destroy(self) -> None:
            pass

    class _StubApi(MiscMixin):
        def __init__(self) -> None:
            self._window = _StubWin()
            self._owns_backend = False
            self._backend_port = 0
            self._restarting = False
            self._allow_close = False

        def request_backend_shutdown(self, **kwargs) -> dict:
            return {"ok": True}

    monkeypatch.setattr(bs_mod, "_release_single_instance", lambda: None)
    monkeypatch.setattr(bs_mod, "_acquire_single_instance", lambda: True)
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: (_ for _ in ()).throw(OSError("boom")))

    api = _StubApi()
    res = api.restart_app()
    assert "error" in res
    assert flags[0] is True and flags[-1] is False


def test_l3_delete_guarded_probes_extended_long_path(monkeypatch):
    """delete_guarded 判存必须使用 _extended_path，避免超 260 字符路径被误判为 missing。"""
    from core import fs_delete

    seen_probe: list[str] = []
    deleted: list[str] = []

    monkeypatch.setattr(fs_delete, "_extended_path", lambda p: "\\\\?\\" + p)
    monkeypatch.setattr(os.path, "lexists", lambda p: (seen_probe.append(p), p.startswith("\\\\?\\"))[1])
    monkeypatch.setattr(fs_delete, "delete_permanent", lambda p, **_kw: deleted.append(p))

    long_target = "C:\\" + ("a" * 80 + "\\") * 4 + "file.bin"
    out = fs_delete.delete_guarded(long_target, permanent=True, channel=fs_delete.CHANNEL_PROGRAM)
    assert out == long_target
    assert seen_probe == ["\\\\?\\" + long_target]
    assert deleted == [long_target]


# ---- 二次审查回归补强：.gui-token ACL、延后 ACL 路径重算、restore_link ask ----


def test_gui_token_sddl_grants_current_user_sid_or_iu_fallback(tmp_path):
    """验证 .gui-token SDDL 显式纳入当前用户 SID（SYSTEM/缺失时回退 IU 只读）且文件可读写覆写。"""
    from backend import runtime_state

    sddl_user = runtime_state._build_gui_token_sddl("S-1-5-21-100-200-300-1001")
    assert "(A;;FA;;;S-1-5-21-100-200-300-1001)" in sddl_user
    assert "(A;;FR;;;IU)" not in sddl_user

    sddl_sys = runtime_state._build_gui_token_sddl("S-1-5-18")
    assert "(A;;FR;;;IU)" in sddl_sys

    sddl_empty = runtime_state._build_gui_token_sddl("")
    assert "(A;;FR;;;IU)" in sddl_empty

    if os.name == "nt":
        cur_sid = runtime_state._get_current_user_sid_windows()
        assert cur_sid.startswith("S-1-5-")
        tok_path = str(tmp_path / ".gui-token")
        written = runtime_state.write_gui_token_state(
            tok_path, {"token": "tok-1", "port": 12345, "instance_id": "i1"}
        )
        assert written == os.path.abspath(tok_path)
        assert runtime_state.read_gui_token(str(tmp_path / "runtime.json"), expected_port=12345) == "tok-1"
        # 再次原子覆写模拟新实例接管，不得报权限错误
        written2 = runtime_state.write_gui_token_state(
            tok_path, {"token": "tok-2", "port": 12346, "instance_id": "i2"}
        )
        assert written2 == os.path.abspath(tok_path)
        assert runtime_state.read_gui_token(str(tmp_path / "runtime.json"), expected_port=12346) == "tok-2"


def test_finalize_deferred_security_resolves_renamed_dst_root(monkeypatch, tmp_path):
    """当 pending 元组保存的是改名前旧路径时，finalize_deferred_security 须用 dst_root + rel_raw 解析。"""
    from core import migrate_acl

    final_root = tmp_path / "final_link"
    sub_dir = final_root / "vault"
    sub_dir.mkdir(parents=True)
    secret = sub_dir / "secret.txt"
    secret.write_bytes(b"abc")

    applied_paths: list[str] = []
    monkeypatch.setattr(
        migrate_acl,
        "apply_security_plan",
        lambda path, *_a, **_kw: (applied_paths.append(str(path)), (True, False))[1],
    )
    meta_ctx = {
        "acl_enabled": True,
        "admin_mode": False,
        "pending_files": [
            ("vault\\secret.txt", "vault\\secret.txt", str(tmp_path / "gone_temp" / "vault" / "secret.txt"), {"need_any": True}),
        ],
        "pending_dirs": [
            ("vault", "vault", str(tmp_path / "gone_temp" / "vault"), {"need_any": True}),
        ],
        "refreshed_rels": set(),
    }
    res = migrate_acl.finalize_deferred_security(
        meta_ctx, src_root=str(tmp_path / "src"), dst_root=str(final_root)
    )
    assert res["acl_applied"] == 2
    assert res["acl_failed"] == 0
    assert applied_paths == [str(secret), str(sub_dir)]


@pytest.mark.skipif(os.name != "nt", reason="junction 还原仅 Windows")
def test_restore_link_refuses_no_watch_and_service_passes_ask_callback(monkeypatch, tmp_path):
    """restore_link 监控失守须触发 ask('nowatch') 并中止；服务层 _task_dir_restore 须传入 ask 回调。"""
    import _winapi
    from core import fs_migrate as fm
    from core import migrate_links
    from backend.service import BackendService

    monkeypatch.setattr(migrate_links, "_registry_path", lambda: str(tmp_path / "links.json"))
    link = tmp_path / "link_nw"
    target = tmp_path / "target_nw"
    target.mkdir()
    (target / "f.bin").write_bytes(b"123")
    _winapi.CreateJunction(str(target), str(link))
    fm.register_link(str(link), str(target), "", files=1, bytes_=3)

    asked: list[tuple[str, dict]] = []
    monkeypatch.setattr(fm.ChangeWatcher, "start", lambda _self, _root: False)
    with pytest.raises(fm.MigrateError) as ei:
        fm.restore_link(str(link), ask=lambda k, p: (asked.append((k, dict(p))), "cancel")[1])
    assert ei.value.message == "aborted"
    assert asked and asked[0][0] == "nowatch"

    # 验证服务层 _task_dir_restore 将 ctx.ask_user 接通给 restore_link，并在 aborted 时记录 cancelled
    seen_ask_callable: list[bool] = []
    recorded_history: list[dict] = []

    def _fake_restore(_link, *, ask=None, **_kw):
        seen_ask_callable.append(callable(ask))
        if callable(ask):
            ask("nowatch", {})
        raise fm.MigrateError("aborted")

    monkeypatch.setattr(fm, "restore_link", _fake_restore)
    monkeypatch.setattr(fm, "record_history", lambda rec: recorded_history.append(dict(rec)))

    class _FakeCtx:
        def __init__(self):
            self.asks: list[tuple[str, dict]] = []
            self.emitted: list[tuple[str, dict]] = []

        def is_cancelled(self) -> bool:
            return False

        def update_progress(self, _info):
            pass

        def emit(self, ev, payload):
            self.emitted.append((ev, dict(payload)))

        def ask_user(self, kind, payload):
            self.asks.append((kind, dict(payload)))
            return "cancel"

    svc = object.__new__(BackendService)
    ctx = _FakeCtx()
    out = svc._task_dir_restore(ctx, {"link": str(link), "permanent": False})
    assert out["ok"] is False and out["code"] == "aborted"
    assert seen_ask_callable == [True]
    assert ctx.asks == [("nowatch", {})]
    assert recorded_history and recorded_history[-1]["status"] == "cancelled"

