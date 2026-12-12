"""目录监控功能独立 TDD 验收与真机对抗测试套件。

严格依据需求规格与公开接口契约编写，重点覆盖：
1. 规则与事件持久化校验、损坏文件防覆盖、暂缺失目录元信息编辑、裁剪与脏数据容错；
2. ChangeWatcher 快速中止、异常退出回调、向后兼容与真实目录失效探测；
3. DirWatchEngine 净增准确性对抗（临时文件、先删后建/日志轮转、既有大文件改名、
   子目录级联删除/移出、嵌套监控去重与失败/退出自动接管、监听线程死亡状态同步）；
4. 管理员精准模式（真机 ETW 抓短命碎文件 + 同盘改名移入验证 RenamePath 0x800、
   start() 异常防死锁与会话清理、未启动 tracer.stop() 不误杀同名活跃会话、零残留、
   跨多窗口持续写入归因、真机写句柄核验排除只读且命中全部多文件、防 PID 复用串号）；
5. 普通权限基础模式（滚动背景基线防突击写入漏检、窗口峰值抓短命进程、PID 复用 CreateTime 隔离）；
6. 后端服务容错、清记录同步内存 last_event、数据目录迁移联动、卸载停止引擎、多实例 ETW 隔离与托盘；
7. 前端静态契约、无障碍属性、CSS 主题变量完整性、多层原生 dialog 与 i18n/XSS 防护。
"""

from __future__ import annotations

import ctypes
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest

from backend.service import create_backend_service
from backend.tray import TrayController, _get_notify_icon_data_cls
from core import dir_watch_store, store
from core.dir_watch import DirWatchEngine
from core.dir_watch_win import (
    DEFAULT_ETW_SESSION_NAME,
    KernelFileEtwTracer,
    ProcessInfoCache,
    _get_win_libs,
    find_write_holders_admin,
)
from core.migrate_watch import (
    FILE_ACTION_ADDED,
    FILE_ACTION_MODIFIED,
    FILE_ACTION_REMOVED,
    FILE_ACTION_RENAMED_NEW_NAME,
    FILE_ACTION_RENAMED_OLD_NAME,
    ChangeWatcher,
)
from core.win_env import is_admin as win_is_admin

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = REPO_ROOT / "web"
PREVIEW_DIR = REPO_ROOT / "preview"


# ---- 通用测试夹具与轻量测试桩 --------------------------------------------


@pytest.fixture()
def isolated_data_dir(tmp_path, monkeypatch) -> Path:
    data_dir = tmp_path / "app_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(store, "app_data_dir", lambda: str(data_dir))
    return data_dir


class _FakeWatcher:
    """可控目录监听器桩：支持模拟启动成败、手动触发事件/溢出/异常退出。"""

    def __init__(
        self,
        on_events,
        on_overflow,
        on_exit=None,
        *,
        fail_roots: set[str] | None = None,
    ) -> None:
        self.on_events = on_events
        self.on_overflow = on_overflow
        self.on_exit = on_exit
        self._fail_roots = {
            os.path.normcase(os.path.abspath(p)) for p in (fail_roots or set())
        }
        self.started_root = ""
        self.started = False
        self.stopped = False

    def start(self, root: str) -> bool:
        self.started_root = root
        if os.path.normcase(os.path.abspath(root)) in self._fail_roots:
            self.started = False
            return False
        self.started = True
        return True

    def stop(self) -> None:
        self.started = False
        self.stopped = True

    def trigger_exit(self) -> None:
        self.started = False
        if callable(self.on_exit):
            self.on_exit()


class _TimeFilteredFakeEtw:
    """严格按 ``since_mono`` 过滤的 ETW 测试桩，用于验证跨窗口记忆是否真正生效。"""

    def __init__(self, records: dict[str, list[tuple[int, bool, float, str, str]]]) -> None:
        self.records = {
            os.path.normcase(os.path.abspath(k)): list(v) for k, v in records.items()
        }
        self.started = False
        self.roots: list[str] = []
        self.flush_calls = 0
        self.query_calls: list[tuple[list[str], float]] = []

    def start(self, roots: list[str]) -> bool:
        self.roots = list(roots)
        self.started = True
        return True

    def set_watch_roots(self, roots: list[str]) -> None:
        self.roots = list(roots)

    def flush(self) -> bool:
        self.flush_calls += 1
        return True

    def stop(self) -> None:
        self.started = False

    def query_path_actors(
        self,
        abs_paths: list[str],
        *,
        since_mono: float,
    ) -> dict[str, list[tuple[int, bool, float, str, str]]]:
        self.query_calls.append((list(abs_paths), float(since_mono)))
        out: dict[str, list[tuple[int, bool, float, str, str]]] = {}
        for p in abs_paths:
            key = os.path.normcase(os.path.abspath(p))
            hits = [item for item in self.records.get(key, []) if item[2] >= since_mono]
            if hits:
                out[key] = hits
        return out


# ==========================================================================
# 一、规则与记录持久化（core.dir_watch_store）
# ==========================================================================


def test_store_validation_rejects_all_invalid_inputs_and_enforces_limits(
    isolated_data_dir: Path, tmp_path: Path
):
    valid_dir = tmp_path / "valid_folder"
    valid_dir.mkdir()
    plain_file = tmp_path / "not_a_dir.txt"
    plain_file.write_text("file", encoding="utf-8")

    # 1) 非 dict 参数
    for bad_payload in (None, "bad", ["x"], 123):
        with pytest.raises(dir_watch_store.DirWatchError) as exc:
            dir_watch_store.add_rule(bad_payload)  # type: ignore[arg-type]
        assert exc.value.code == "INVALID_ARGS"

    # 2) 空路径与含 NUL 字节路径
    for bad_path in ("", "   ", None, str(valid_dir) + "\x00evil"):
        with pytest.raises(dir_watch_store.DirWatchError) as exc:
            dir_watch_store.add_rule({"path": bad_path})
        assert exc.value.code == "INVALID_PATH"

    # 3) 不存在路径 & 指向普通文件而非目录
    for missing in (str(tmp_path / "no_such_dir"), str(plain_file)):
        with pytest.raises(dir_watch_store.DirWatchError) as exc:
            dir_watch_store.add_rule({"path": missing})
        assert exc.value.code == "PATH_NOT_FOUND"

    # 4) 禁止整个盘符根与 UNC 共享根
    if os.name == "nt":
        cur_drive = os.path.splitdrive(str(valid_dir))[0]
        for forbidden_root in (f"{cur_drive}\\", f"{cur_drive}/", "C:\\", r"\\server\share", r"\\server\share\\"):
            with pytest.raises(dir_watch_store.DirWatchError) as exc:
                dir_watch_store.add_rule({"path": forbidden_root})
            assert exc.value.code == "DRIVE_ROOT_FORBIDDEN", f"未拦截根目录: {forbidden_root}"

    # 5) 各种非法/非有限阈值（含 bool True/False）
    bad_thresholds: list[Any] = [
        0,
        -1,
        -5,
        102401,
        "0",
        "-5",
        "inf",
        "-inf",
        "nan",
        "NaN",
        float("inf"),
        float("-inf"),
        float("nan"),
        True,
        False,
        "abc",
        object(),
    ]
    for thr in bad_thresholds:
        with pytest.raises(dir_watch_store.DirWatchError) as exc:
            dir_watch_store.add_rule({"path": str(valid_dir), "threshold_mb": thr})
        assert exc.value.code == "INVALID_THRESHOLD", f"非法阈值未被拦截: {thr!r}"

    # 6) 正常写入 + 字段完整性 + 备注长度裁剪与换行清理 + 字符串布尔解析
    long_note = "A" * 80 + "\r\n" + "B" * 80
    r0 = dir_watch_store.add_rule(
        {
            "path": str(valid_dir) + os.sep,
            "threshold_mb": None,
            "enabled": "false",
            "notify": "off",
            "note": long_note,
        }
    )
    assert set(r0.keys()) == {
        "id",
        "path",
        "enabled",
        "threshold_mb",
        "notify",
        "note",
        "created_at",
    }
    assert r0["path"] == str(valid_dir)
    assert r0["threshold_mb"] == 50
    assert r0["enabled"] is False
    assert r0["notify"] is False
    assert len(r0["note"]) <= 120
    assert "\n" not in r0["note"] and "\r" not in r0["note"]
    assert isinstance(r0["created_at"], float) and r0["created_at"] > 0

    # 持久化文件必须位于 store.app_data_dir()/dir_watch.json
    assert (isolated_data_dir / "dir_watch.json").is_file()

    # 7) 大小写不敏感 + 尾斜杠重复拦截
    for dup_variant in (str(valid_dir).upper(), str(valid_dir).lower() + "\\"):
        with pytest.raises(dir_watch_store.DirWatchError) as exc:
            dir_watch_store.add_rule({"path": dup_variant})
        assert exc.value.code == "DUPLICATE_WATCH"

    # 8) 边界合法阈值（1 与 102400）及 20 条数量上限
    d_min = tmp_path / "d_min"
    d_max = tmp_path / "d_max"
    d_min.mkdir()
    d_max.mkdir()
    assert dir_watch_store.add_rule({"path": str(d_min), "threshold_mb": 1})["threshold_mb"] == 1
    assert dir_watch_store.add_rule({"path": str(d_max), "threshold_mb": 102400})["threshold_mb"] == 102400

    # 填满剩余 17 条达到 20 条上限
    for i in range(17):
        sub = tmp_path / f"slot_{i}"
        sub.mkdir()
        dir_watch_store.add_rule({"path": str(sub), "threshold_mb": ""})
    assert len(dir_watch_store.list_rules()) == 20

    # 4) 尝试 update_rule 改为重复路径或非法阈值或不存在 id 均需拦截
    with pytest.raises(dir_watch_store.DirWatchError) as exc_nf:
        dir_watch_store.update_rule("nonexistent-id", {"note": "x"})
    assert exc_nf.value.code == "NOT_FOUND"
    with pytest.raises(dir_watch_store.DirWatchError) as exc_uthr:
        dir_watch_store.update_rule(r0["id"], {"threshold_mb": True})
    assert exc_uthr.value.code == "INVALID_THRESHOLD"
    with pytest.raises(dir_watch_store.DirWatchError) as exc_udup:
        dir_watch_store.update_rule(r0["id"], {"path": str(d_min).upper()})
    assert exc_udup.value.code == "DUPLICATE_WATCH"

    # 第 21 个及更多监控目录可正常添加，不受数量上限拦截
    extra_dir = tmp_path / "slot_21"
    extra_dir.mkdir()
    r21 = dir_watch_store.add_rule({"path": str(extra_dir)})
    assert r21["path"] == str(extra_dir)
    assert len(dir_watch_store.list_rules()) == 21


def test_store_corrupt_rules_file_refuses_writes_without_overwriting(
    isolated_data_dir: Path, tmp_path: Path
):
    rules_file = isolated_data_dir / "dir_watch.json"
    corrupt_bytes = b'{"version": 1, "rules": [{"id": "keep-me", "path": "C:\\\\Broken'
    rules_file.write_bytes(corrupt_bytes)

    valid_dir = tmp_path / "target"
    valid_dir.mkdir()

    # 读列表不崩溃
    assert dir_watch_store.list_rules() == []

    # 任何写操作都必须报 CORRUPT_STORE 且原文件字节一字不改
    with pytest.raises(dir_watch_store.DirWatchError) as exc_add:
        dir_watch_store.add_rule({"path": str(valid_dir)})
    assert exc_add.value.code == "CORRUPT_STORE"
    assert rules_file.read_bytes() == corrupt_bytes

    with pytest.raises(dir_watch_store.DirWatchError) as exc_upd:
        dir_watch_store.update_rule("keep-me", {"note": "try overwrite"})
    assert exc_upd.value.code == "CORRUPT_STORE"
    assert rules_file.read_bytes() == corrupt_bytes

    with pytest.raises(dir_watch_store.DirWatchError) as exc_tog:
        dir_watch_store.toggle_rule("keep-me", False)
    assert exc_tog.value.code == "CORRUPT_STORE"
    assert rules_file.read_bytes() == corrupt_bytes

    with pytest.raises(dir_watch_store.DirWatchError) as exc_del:
        dir_watch_store.delete_rule("keep-me")
    assert exc_del.value.code == "CORRUPT_STORE"
    assert rules_file.read_bytes() == corrupt_bytes

    # 通过后端服务调用同样必须返回 CORRUPT_STORE 且绝不覆盖损坏文件
    svc = create_backend_service(
        port=0, enable_trigger_engine=False, enable_dir_watch=False
    )
    try:
        for action, payload in (
            ("dirwatch.rules_add", {"path": str(valid_dir)}),
            ("dirwatch.rules_update", {"id": "keep-me", "note": "x"}),
            ("dirwatch.rules_toggle", {"id": "keep-me", "enabled": False}),
            ("dirwatch.rules_delete", {"id": "keep-me"}),
        ):
            res = svc.scheduler.dispatch(action, payload)
            assert res["ok"] is False
            err_code = res.get("code") or (res.get("error") or {}).get("code")
            assert err_code == "CORRUPT_STORE", f"{action} 未返回 CORRUPT_STORE: {res}"
            assert rules_file.read_bytes() == corrupt_bytes
    finally:
        svc.stop()


def test_store_missing_dir_allows_metadata_edit_and_toggle_but_blocks_new_missing_path(
    isolated_data_dir: Path, tmp_path: Path
):
    ephemeral_dir = tmp_path / "will_disappear"
    ephemeral_dir.mkdir()
    r = dir_watch_store.add_rule(
        {"path": str(ephemeral_dir), "threshold_mb": 50, "notify": True, "note": "初始"}
    )

    # 规则保存后目录被外部删除
    shutil.rmtree(ephemeral_dir)
    assert not ephemeral_dir.exists()

    # 1) 不传 path，仅编辑元信息 -> 必须成功
    upd1 = dir_watch_store.update_rule(
        r["id"], {"threshold_mb": 120, "notify": False, "note": "目录暂缺时改备注"}
    )
    assert upd1["threshold_mb"] == 120
    assert upd1["notify"] is False
    assert upd1["note"] == "目录暂缺时改备注"

    # 2) 前端表单通常回传原 path（含不同大小写/尾斜杠）-> 保持同一路径不变，绝不能报 PATH_NOT_FOUND
    upd2 = dir_watch_store.update_rule(
        r["id"],
        {
            "path": str(ephemeral_dir).upper() + "\\",
            "threshold_mb": 88,
            "notify": True,
            "note": "回传同路径",
        },
    )
    assert upd2["threshold_mb"] == 88
    assert upd2["notify"] is True
    assert upd2["note"] == "回传同路径"

    # 3) 暂停与恢复开关 -> 必须成功
    assert dir_watch_store.toggle_rule(r["id"], False)["enabled"] is False
    assert dir_watch_store.toggle_rule(r["id"], True)["enabled"] is True

    # 4) 试图改为另一个不存在的新目录 -> 必须拦截报 PATH_NOT_FOUND
    with pytest.raises(dir_watch_store.DirWatchError) as exc:
        dir_watch_store.update_rule(r["id"], {"path": str(tmp_path / "another_missing")})
    assert exc.value.code == "PATH_NOT_FOUND"

    # 5) 改为已存在的新目录 -> 成功
    replacement = tmp_path / "replacement_dir"
    replacement.mkdir()
    upd3 = dir_watch_store.update_rule(r["id"], {"path": str(replacement)})
    assert upd3["path"] == str(replacement)


def test_store_events_prune_500_limit_30d_age_and_dirty_fields(isolated_data_dir: Path):
    events_file = isolated_data_dir / "dir_watch_events.json"
    now_ts = 1_900_000_000.0

    # 1) 预置 520 条有效记录 + 2 条超 30 天记录 + 1 条 29.9 天边界记录
    seed = []
    for i in range(520):
        seed.append(
            {
                "id": f"ev_{i:04d}",
                "rule_id": "r1",
                "watch_path": r"C:\Watch\A",
                "timestamp": now_ts - (520 - i),  # ev_0519 最新，ev_0000 最旧
                "net_bytes": (i + 1) * 1024,
            }
        )
    seed.append(
        {
            "id": "expired_old",
            "rule_id": "r1",
            "watch_path": r"C:\Watch\A",
            "timestamp": now_ts - 30 * 86400 - 60,
            "net_bytes": 99999,
        }
    )
    seed.append(
        {
            "id": "boundary_keep",
            "rule_id": "r1",
            "watch_path": r"C:\Watch\A",
            "timestamp": now_ts - 30 * 86400 + 60,
            "net_bytes": 12345,
        }
    )
    events_file.write_text(json.dumps({"version": 1, "events": seed}), encoding="utf-8")

    # 追加 1 条新记录，验证滚动保留最新 500 条（不按 30 天淘汰，超 30 天记录若在新近 500 条内也保留）
    newest = dir_watch_store.append_event(
        {
            "id": "ev_newest",
            "rule_id": "r1",
            "watch_path": r"C:\Watch\A",
            "timestamp": now_ts + 10,
            "net_bytes": 5 * 1024 * 1024,
        },
        now_ts=now_ts + 10,
    )
    assert newest["id"] == "ev_newest"

    listed = dir_watch_store.list_events()
    assert len(listed) == 500
    assert listed[0]["id"] == "ev_newest"
    ids = {e["id"] for e in listed}
    assert "ev_0519" in ids
    assert "ev_0000" not in ids
    # 验证时间戳严格降序
    ts_list = [e["timestamp"] for e in listed]
    assert ts_list == sorted(ts_list, reverse=True)

    # 落盘文件同样已被滚动限制在 500 条
    persisted = json.loads(events_file.read_text(encoding="utf-8"))
    assert len(persisted["events"]) == 500

    # 2) 验证超 30 天甚至数年的记录永不因天数被自动淘汰，同时验证时间搜索、程序筛选与按条件清理
    import datetime as _dt

    ts_a = _dt.datetime(2025, 3, 14, 9, 25, 0).timestamp()
    ts_b = _dt.datetime(2026, 12, 5, 23, 1, 0).timestamp()
    ts_c = _dt.datetime(2026, 12, 5, 23, 2, 0).timestamp()
    ts_d = _dt.datetime(2026, 11, 1, 10, 0, 0).timestamp()
    events_file.write_text(
        json.dumps(
            {
                "version": 1,
                "events": [
                    {
                        "id": "old_2025",
                        "rule_id": "r1",
                        "watch_path": r"C:\W",
                        "timestamp": ts_a,
                        "net_bytes": 1024,
                        "processes": [{"pid": 11, "name": "WeChat.exe", "confidence": "exact", "bytes": 1024}],
                    },
                    {
                        "id": "mid_nov",
                        "rule_id": "r1",
                        "watch_path": r"C:\W",
                        "timestamp": ts_d,
                        "net_bytes": 1536,
                        "processes": [{"pid": 12, "name": "WeChat.exe", "confidence": "exact", "bytes": 1536}],
                    },
                    {
                        "id": "new_2026",
                        "rule_id": "r1",
                        "watch_path": r"C:\W",
                        "timestamp": ts_b,
                        "net_bytes": 2048,
                        "processes": [{"pid": 22, "name": "explorer.exe", "confidence": "exact", "bytes": 2048}],
                    },
                    {
                        "id": "no_proc_2026",
                        "rule_id": "r2",
                        "watch_path": r"C:\W2",
                        "timestamp": ts_c,
                        "net_bytes": 4096,
                        "processes": [],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    all_checked = dir_watch_store.list_events()
    assert [e["id"] for e in all_checked] == ["no_proc_2026", "new_2026", "mid_nov", "old_2025"]

    q_time = dir_watch_store.query_events(time_query="2025-03-14")
    assert [e["id"] for e in q_time["events"]] == ["old_2025"]
    assert q_time["total_count"] == 4
    assert q_time["process_options"] == ["explorer.exe", "WeChat.exe"]
    assert q_time["has_unknown_process"] is True

    q_hm = dir_watch_store.query_events(time_query="23:01")
    assert [e["id"] for e in q_hm["events"]] == ["new_2026"]

    q_proc = dir_watch_store.query_events(process="wechat.exe")
    assert [e["id"] for e in q_proc["events"]] == ["mid_nov", "old_2025"]

    q_unk = dir_watch_store.query_events(process=dir_watch_store.UNKNOWN_PROCESS_FILTER)
    assert [e["id"] for e in q_unk["events"]] == ["no_proc_2026"]

    q_range = dir_watch_store.query_events(since_ts=ts_b - 10, until_ts=ts_b + 10)
    assert [e["id"] for e in q_range["events"]] == ["new_2026"]

    # 2b) 按条件清理（dry_run 预览 + 超过 N 天 + 按时间段 + 按目录保留最近 N 条 + 非法参数校验）
    dry_days = dir_watch_store.prune_events_by_policy(
        mode="older_than_days", days=100, dry_run=True, now_ts=ts_c
    )
    assert dry_days["removed"] == 1 and dry_days["remaining"] == 3
    assert len(dir_watch_store.list_events()) == 4  # dry_run 绝不落盘修改

    res_days = dir_watch_store.prune_events_by_policy(
        mode="older_than_days", days=100, dry_run=False, now_ts=ts_c
    )
    assert res_days["removed"] == 1
    assert [e["id"] for e in dir_watch_store.list_events()] == ["no_proc_2026", "new_2026", "mid_nov"]

    # 按时间段删除 mid_nov（保留 r2 与 new_2026）
    res_range = dir_watch_store.prune_events_by_policy(
        rule_id="r1", mode="date_range", since_ts=ts_d - 60, until_ts=ts_d + 60
    )
    assert res_range["removed"] == 1
    assert [e["id"] for e in dir_watch_store.list_events()] == ["no_proc_2026", "new_2026"]

    # 按目录保留最近 0 条（只清 r1，不伤 r2）
    res_keep = dir_watch_store.prune_events_by_policy(rule_id="r1", mode="keep_latest", keep_count=0)
    assert res_keep["removed"] == 1
    assert [e["id"] for e in dir_watch_store.list_events()] == ["no_proc_2026"]

    # 非法清理参数拦截（含小数不静默四舍五入）
    for bad_kwargs in (
        {"mode": "alien"},
        {"mode": "older_than_days", "days": 0},
        {"mode": "older_than_days", "days": True},
        {"mode": "older_than_days", "days": 12.7},
        {"mode": "older_than_days", "days": "12.7"},
        {"mode": "keep_latest", "keep_count": -1},
        {"mode": "keep_latest", "keep_count": 501},
        {"mode": "keep_latest", "keep_count": 3.5},
        {"mode": "keep_latest", "keep_count": "3.5"},
        {"mode": "date_range"},
    ):
        with pytest.raises(dir_watch_store.DirWatchError) as exc_bad:
            dir_watch_store.prune_events_by_policy(**bad_kwargs)
        assert exc_bad.value.code == "INVALID_ARGS"

    # 3) 各种脏字段安全降级不崩溃
    dirty_payload = {
        "version": 1,
        "events": [
            "not-a-dict",
            {"id": "missing_path", "rule_id": "r1"},  # 缺 watch_path 应跳过
            {
                "id": "dirty_1",
                "rule_id": "r1",
                "watch_path": r"C:\Dirty",
                "timestamp": "not-a-float",
                "net_bytes": "nan",
                "written_bytes": "inf",
                "file_count": -15,
                "overflowed": "yes",
                "mode": "alien_mode",
                "top_files": [
                    123,
                    {"rel": "", "delta": 500},
                    {"rel": "ok.bin", "delta": "nan"},
                    {"rel": "neg.bin", "delta": -999},
                ],
                "processes": [
                    None,
                    {
                        "pid": "inf",
                        "name": "",
                        "exe": None,
                        "confidence": "SUPER_SURE",
                        "bytes": -100,
                        "hits": "nan",
                    },
                ],
            },
        ],
    }
    events_file.write_text(json.dumps(dirty_payload), encoding="utf-8")
    cleaned = dir_watch_store.list_events()
    assert len(cleaned) == 1
    ev = cleaned[0]
    assert ev["id"] == "dirty_1"
    assert ev["net_bytes"] == 0
    assert ev["written_bytes"] == 0
    assert ev["file_count"] == 0
    assert ev["mode"] == "basic"
    assert math.isfinite(ev["timestamp"])
    assert ev["top_files"] == [{"rel": "ok.bin", "delta": 0}, {"rel": "neg.bin", "delta": 0}]
    assert ev["processes"] == [
        {"pid": 0, "name": "unknown", "exe": "", "confidence": "inferred", "bytes": 0, "hits": 0}
    ]

    # 4) events 文件 JSON 损坏时不崩溃返回空列表
    events_file.write_bytes(b"{broken-events-json")
    assert dir_watch_store.list_events() == []


# ==========================================================================
# 二、ChangeWatcher 与 DirWatchEngine 净增准确性对抗
# ==========================================================================


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_change_watcher_fast_stop_callbacks_and_compat(tmp_path: Path):
    # 连续 3 次空闲启停，每次 stop() 都必须 < 0.5 秒（绝不能每次干等 1 秒 _POLL_MS）
    exit_calls: list[int] = []
    for idx in range(3):
        sub = tmp_path / f"fast_{idx}"
        sub.mkdir()
        w = ChangeWatcher(on_exit=lambda: exit_calls.append(1))
        assert w.start(str(sub)) is True
        time.sleep(0.08)
        t0 = time.monotonic()
        w.stop()
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5, f"第 {idx} 次 stop() 耗时 {elapsed:.3f}s，疑似仍在等待 1s 轮询超时"
        assert w.started is False
    # 正常 stop() 不应触发异常退出回调 on_exit
    assert exit_calls == []

    # 向后兼容 take() / snapshot() / event_count() / has_events() / on_overflow + 回调异常隔离
    seen_events: list[tuple[int, str]] = []
    overflow_hits: list[int] = []

    def _flaky_on_events(batch: list[tuple[int, str]]) -> None:
        seen_events.extend(batch)
        if len(seen_events) == 1:
            raise RuntimeError("callback boom should not kill watcher thread")

    w2 = ChangeWatcher(
        on_events=_flaky_on_events,
        on_overflow=lambda: overflow_hits.append(1),
    )
    assert w2.start(str(tmp_path)) is True
    try:
        (tmp_path / "f1.txt").write_bytes(b"111")
        time.sleep(0.1)
        (tmp_path / "f2.txt").write_bytes(b"222")
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and w2.event_count() < 2:
            time.sleep(0.05)

        assert w2.has_events() is True
        assert w2.event_count() >= 2
        snap = w2.snapshot()
        assert any("f1.txt" in p for p in snap)
        taken = w2.take()
        assert taken == snap
        assert w2.take() == set()
        assert w2.event_count() >= 2  # take() 不清累计条数

        # 触发溢出通知
        w2._mark_overflow()
        assert w2.overflowed is True
        assert len(overflow_hits) == 1
    finally:
        t0 = time.monotonic()
        w2.stop()
        assert (time.monotonic() - t0) < 0.5


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_change_watcher_on_exit_when_dir_fails_real_and_simulated(tmp_path: Path, monkeypatch):
    # 1) 真机场景：启动监控后直接删除监控空目录（CreateFileW 带 FILE_SHARE_DELETE）
    # 验证删除监控目录后线程能感知失败并触发 on_exit（不保留假活状态）
    doomed = tmp_path / "doomed_dir"
    doomed.mkdir()
    real_exit_evt = threading.Event()
    w_real = ChangeWatcher(on_exit=real_exit_evt.set)
    assert w_real.start(str(doomed)) is True
    try:
        time.sleep(0.1)
        os.rmdir(doomed)
        exited = real_exit_evt.wait(timeout=3.0)
        assert exited is True, "被监控目录被删除后，ChangeWatcher 未在 3 秒内触发 on_exit！"
        assert w_real.overflowed is True
    finally:
        w_real.stop()

    # 2) 确定性错误码场景：模拟 ReadDirectoryChangesW 返回句柄失效失败
    sim_exit_evt = threading.Event()
    fake_dir = tmp_path / "sim_dir"
    fake_dir.mkdir()

    class _FailK32:
        def CreateFileW(self, *_a):
            return 0x1234

        def CreateEventW(self, *_a):
            return 0x5678

        def ReadDirectoryChangesW(self, *_a):
            ctypes.set_last_error(5)  # ERROR_ACCESS_DENIED
            return 0

        def CancelIoEx(self, *_a):
            return 1

        def CloseHandle(self, *_a):
            return 1

    import core.migrate_watch as mw_mod

    monkeypatch.setattr(mw_mod, "_kernel32", lambda: _FailK32())
    w_sim = ChangeWatcher(on_exit=sim_exit_evt.set)
    assert w_sim.start(str(fake_dir)) is True
    try:
        assert sim_exit_evt.wait(timeout=2.0) is True
        assert w_sim.overflowed is True
    finally:
        w_sim.stop()


def test_engine_ephemeral_temp_file_and_log_rotation_zero_net(
    isolated_data_dir: Path, tmp_path: Path
):
    watch_dir = tmp_path / "net_test"
    watch_dir.mkdir()
    rule = dir_watch_store.add_rule({"path": str(watch_dir), "threshold_mb": 2})

    emitted: list[dict[str, Any]] = []
    engine = DirWatchEngine(
        is_admin_fn=lambda: False,
        watcher_factory=lambda oe, oo, ex=None: _FakeWatcher(oe, oo, ex),
        basic_holders_fn=lambda _p, _c: [],
        proc_io_fn=lambda: {},
        on_event=emitted.append,
        settle_quiet_s=2.0,
        settle_max_hold_s=5.0,
        idle_expire_s=60.0,
        tick_interval_s=10.0,
    )
    engine.start()
    try:
        # 场景 1：写完 3MB 临时文件后立即删除 -> 净增 0，绝不误报
        tmp_f = watch_dir / "temp_3m.tmp"
        tmp_f.write_bytes(b"T" * (3 * 1024 * 1024))
        engine.handle_fs_events(
            rule["id"],
            [(FILE_ACTION_ADDED, "temp_3m.tmp"), (FILE_ACTION_MODIFIED, "temp_3m.tmp")],
            now_mono=10.0,
        )
        tmp_f.unlink()
        engine.handle_fs_events(
            rule["id"], [(FILE_ACTION_REMOVED, "temp_3m.tmp")], now_mono=10.2
        )
        assert engine.poll_settle_once(now_mono=15.0) == []
        assert emitted == []

        # 场景 2：先删后建 / 日志轮转（已知存在的 3MB 文件同窗口先 REMOVED 再 ADDED 同体积新文件）
        # 先建立已知存在的 3MB 文件基线（首次 MODIFIED 只建基线不计增量）
        rot_old = watch_dir / "service.log.1"
        rot_old.write_bytes(b"L" * (3 * 1024 * 1024))
        engine.handle_fs_events(
            rule["id"], [(FILE_ACTION_MODIFIED, "service.log.1")], now_mono=100.0
        )
        # 同窗口先删旧 3MB 文件
        rot_old.unlink()
        engine.handle_fs_events(
            rule["id"], [(FILE_ACTION_REMOVED, "service.log.1")], now_mono=101.0
        )
        # 此时窗口内部净增为负，但对外展示 pending_net_bytes 必须截断 >= 0
        st_mid = engine.get_status()
        assert st_mid["rules"][0]["pending_net_bytes"] == 0

        # 再建同体积 3MB 新文件（不同名轮转）
        rot_new = watch_dir / "service.log"
        rot_new.write_bytes(b"N" * (3 * 1024 * 1024))
        engine.handle_fs_events(
            rule["id"], [(FILE_ACTION_ADDED, "service.log")], now_mono=101.5
        )
        assert engine.poll_settle_once(now_mono=110.0) == []
        assert emitted == []

        # 场景 2B：同名先删后建（刚建的 service.log 已在 known_sizes 中为 3MB）
        rot_new.unlink()
        engine.handle_fs_events(
            rule["id"], [(FILE_ACTION_REMOVED, "service.log")], now_mono=200.0
        )
        rot_new.write_bytes(b"R" * (3 * 1024 * 1024))
        engine.handle_fs_events(
            rule["id"], [(FILE_ACTION_ADDED, "service.log")], now_mono=200.3
        )
        assert engine.poll_settle_once(now_mono=210.0) == []
        assert emitted == []
    finally:
        engine.stop()


def test_engine_rename_preexisting_large_file_zero_net_and_new_file_rename_preserved(
    isolated_data_dir: Path, tmp_path: Path
):
    watch_dir = tmp_path / "rename_test"
    watch_dir.mkdir()
    sub_dir = watch_dir / "nested"
    sub_dir.mkdir()

    # 监控启动前就存在的 3MB 大文件（绝不在初始账本中）
    pre_file = watch_dir / "legacy_3m.dat"
    pre_file.write_bytes(b"P" * (3 * 1024 * 1024))

    rule = dir_watch_store.add_rule({"path": str(watch_dir), "threshold_mb": 2})
    emitted: list[dict[str, Any]] = []
    engine = DirWatchEngine(
        is_admin_fn=lambda: False,
        watcher_factory=lambda oe, oo, ex=None: _FakeWatcher(oe, oo, ex),
        basic_holders_fn=lambda _p, _c: [],
        proc_io_fn=lambda: {},
        on_event=emitted.append,
        settle_quiet_s=2.0,
        tick_interval_s=10.0,
    )
    engine.start()
    try:
        # 1) 成对同目录改名既有大文件 -> 净增为 0，绝不误报
        renamed1 = watch_dir / "legacy_renamed.dat"
        pre_file.rename(renamed1)
        engine.handle_fs_events(
            rule["id"],
            [
                (FILE_ACTION_RENAMED_OLD_NAME, "legacy_3m.dat"),
                (FILE_ACTION_RENAMED_NEW_NAME, "legacy_renamed.dat"),
            ],
            now_mono=50.0,
        )
        assert engine.poll_settle_once(now_mono=55.0) == []
        assert emitted == []

        # 2) 再次改名移动到监控目录内的子目录 -> 依然净增为 0
        renamed2 = sub_dir / "legacy_moved.dat"
        renamed1.rename(renamed2)
        engine.handle_fs_events(
            rule["id"],
            [
                (FILE_ACTION_RENAMED_OLD_NAME, "legacy_renamed.dat"),
                (FILE_ACTION_RENAMED_NEW_NAME, os.path.join("nested", "legacy_moved.dat")),
            ],
            now_mono=60.0,
        )
        assert engine.poll_settle_once(now_mono=65.0) == []
        assert emitted == []

        # 3) 对改名后的既有大文件仅追加 0.5MB（< 2MB 阈值）-> 仍不误报
        with open(renamed2, "ab") as fh:
            fh.write(b"x" * (512 * 1024))
        engine.handle_fs_events(
            rule["id"],
            [(FILE_ACTION_MODIFIED, os.path.join("nested", "legacy_moved.dat"))],
            now_mono=70.0,
        )
        assert engine.poll_settle_once(now_mono=75.0) == []
        assert emitted == []

        # 4) 再追加 2.0MB -> 触发结算，净增只计新增 2.5MB，绝不把原 3MB 算成 5.5MB
        with open(renamed2, "ab") as fh:
            fh.write(b"y" * (2 * 1024 * 1024))
        engine.handle_fs_events(
            rule["id"],
            [(FILE_ACTION_MODIFIED, os.path.join("nested", "legacy_moved.dat"))],
            now_mono=76.0,
        )
        settled = engine.poll_settle_once(now_mono=80.0)
        assert len(settled) == 1
        assert 2_400_000 <= settled[0]["net_bytes"] <= 2_700_000

        # 5) 窗口内新建 3MB 文件随后改名 -> 净增保持 3MB（不双算），且 top_files 显示新文件名
        part = watch_dir / "dl.part"
        final = watch_dir / "dl.iso"
        part.write_bytes(b"D" * (3 * 1024 * 1024))
        engine.handle_fs_events(rule["id"], [(FILE_ACTION_ADDED, "dl.part")], now_mono=100.0)
        part.rename(final)
        engine.handle_fs_events(
            rule["id"],
            [
                (FILE_ACTION_RENAMED_OLD_NAME, "dl.part"),
                (FILE_ACTION_RENAMED_NEW_NAME, "dl.iso"),
            ],
            now_mono=100.5,
        )
        settled2 = engine.poll_settle_once(now_mono=105.0)
        assert len(settled2) == 1
        assert settled2[0]["net_bytes"] == 3 * 1024 * 1024
        assert settled2[0]["top_files"][0]["rel"] == "dl.iso"
    finally:
        engine.stop()


def test_engine_subdir_removal_and_move_out_cascade_deducts_without_hitting_sibling(
    isolated_data_dir: Path, tmp_path: Path
):
    watch_dir = tmp_path / "cascade_test"
    sub = watch_dir / "sub"
    deep = sub / "deep"
    sibling = watch_dir / "sub2"  # 前缀相似，绝不可被误扣
    deep.mkdir(parents=True)
    sibling.mkdir(parents=True)

    rule = dir_watch_store.add_rule({"path": str(watch_dir), "threshold_mb": 2})
    emitted: list[dict[str, Any]] = []
    engine = DirWatchEngine(
        is_admin_fn=lambda: False,
        watcher_factory=lambda oe, oo, ex=None: _FakeWatcher(oe, oo, ex),
        basic_holders_fn=lambda _p, _c: [],
        proc_io_fn=lambda: {},
        on_event=emitted.append,
        settle_quiet_s=2.0,
        tick_interval_s=10.0,
    )
    engine.start()
    try:
        # 1) 在 sub/ 与 sub/deep/ 写合计 3MB，在 sub2/ 写 0.5MB
        (sub / "a.bin").write_bytes(b"A" * (1536 * 1024))
        (deep / "b.bin").write_bytes(b"B" * (1536 * 1024))
        (sibling / "keep.bin").write_bytes(b"K" * (512 * 1024))
        engine.handle_fs_events(
            rule["id"],
            [
                (FILE_ACTION_ADDED, os.path.join("sub", "a.bin")),
                (FILE_ACTION_ADDED, os.path.join("sub", "deep", "b.bin")),
                (FILE_ACTION_ADDED, os.path.join("sub2", "keep.bin")),
            ],
            now_mono=10.0,
        )
        # 此时净增 3.5MB 已超阈值
        assert engine.get_status()["rules"][0]["pending_net_bytes"] == (3584 * 1024)

        # 整体删除 sub 目录，仅投递父目录级 REMOVED("sub")
        shutil.rmtree(sub)
        engine.handle_fs_events(
            rule["id"], [(FILE_ACTION_REMOVED, "sub")], now_mono=10.5
        )
        # 净增应精准跌回 0.5MB（只剩 sub2/keep.bin），不误报
        assert engine.get_status()["rules"][0]["pending_net_bytes"] == (512 * 1024)
        assert engine.poll_settle_once(now_mono=15.0) == []
        assert emitted == []

        # 2) 验证整棵子目录被移出（仅收到单条 RENAMED_OLD_NAME）同样级联扣减
        mov = watch_dir / "moved_sub"
        mov.mkdir()
        (mov / "c.bin").write_bytes(b"C" * (3 * 1024 * 1024))
        engine.handle_fs_events(
            rule["id"], [(FILE_ACTION_ADDED, os.path.join("moved_sub", "c.bin"))], now_mono=100.0
        )
        shutil.rmtree(mov)
        engine.handle_fs_events(
            rule["id"], [(FILE_ACTION_RENAMED_OLD_NAME, "moved_sub")], now_mono=100.4
        )
        assert engine.poll_settle_once(now_mono=110.0) == []
        assert emitted == []
    finally:
        engine.stop()


def test_engine_nested_watch_dedup_child_start_failure_and_exit_takeover(
    isolated_data_dir: Path, tmp_path: Path
):
    parent = tmp_path / "parent"
    child = parent / "child"
    child.mkdir(parents=True)

    r_parent = dir_watch_store.add_rule({"path": str(parent), "threshold_mb": 1})
    r_child = dir_watch_store.add_rule({"path": str(child), "threshold_mb": 1})

    # 子场景 A：父子均启动成功 -> child 下写入只计入 child
    created_watchers: dict[str, _FakeWatcher] = {}

    def _make_ok_watcher(oe, oo, ex=None):
        w = _FakeWatcher(oe, oo, ex)
        orig_start = w.start

        def _wrapped_start(root: str) -> bool:
            ok = orig_start(root)
            created_watchers[os.path.normcase(os.path.abspath(root))] = w
            return ok

        w.start = _wrapped_start  # type: ignore[method-assign]
        return w

    eng1 = DirWatchEngine(
        is_admin_fn=lambda: False,
        watcher_factory=_make_ok_watcher,
        basic_holders_fn=lambda _p, _c: [],
        proc_io_fn=lambda: {},
        settle_quiet_s=1.0,
        tick_interval_s=10.0,
    )
    eng1.start()
    try:
        f_child = child / "in_child.bin"
        f_child.write_bytes(b"1" * (2 * 1024 * 1024))
        eng1.handle_fs_events(
            r_parent["id"], [(FILE_ACTION_ADDED, os.path.join("child", "in_child.bin"))], now_mono=10.0
        )
        eng1.handle_fs_events(
            r_child["id"], [(FILE_ACTION_ADDED, "in_child.bin")], now_mono=10.0
        )
        settled = eng1.poll_settle_once(now_mono=13.0)
        assert [e["rule_id"] for e in settled] == [r_child["id"]]

        # 子场景 B：child 监听线程运行中异常退出 -> parent 立即接管 child 下后续写入！
        w_child = created_watchers[os.path.normcase(os.path.abspath(str(child)))]
        w_child.trigger_exit()
        st_after_exit = {r["id"]: r for r in eng1.get_status()["rules"]}
        assert st_after_exit[r_child["id"]]["active"] is False
        assert st_after_exit[r_child["id"]]["error"] != ""

        f_takeover = child / "after_exit.bin"
        f_takeover.write_bytes(b"2" * (2 * 1024 * 1024))
        eng1.handle_fs_events(
            r_parent["id"],
            [(FILE_ACTION_ADDED, os.path.join("child", "after_exit.bin"))],
            now_mono=30.0,
        )
        settled_takeover = eng1.poll_settle_once(now_mono=33.0)
        assert len(settled_takeover) == 1
        assert settled_takeover[0]["rule_id"] == r_parent["id"]
    finally:
        eng1.stop()

    # 子场景 C：child 监听器启动阶段即失败（start() 返回 False）-> parent 自动接管不漏监
    eng2 = DirWatchEngine(
        is_admin_fn=lambda: False,
        watcher_factory=lambda oe, oo, ex=None: _FakeWatcher(
            oe, oo, ex, fail_roots={str(child)}
        ),
        basic_holders_fn=lambda _p, _c: [],
        proc_io_fn=lambda: {},
        settle_quiet_s=1.0,
        tick_interval_s=10.0,
    )
    eng2.start()
    try:
        st_map = {r["id"]: r for r in eng2.get_status()["rules"]}
        assert st_map[r_parent["id"]]["active"] is True
        assert st_map[r_child["id"]]["active"] is False
        assert st_map[r_child["id"]]["error"] == "watch_start_failed"

        f_fail_takeover = child / "start_fail_takeover.bin"
        f_fail_takeover.write_bytes(b"3" * (2 * 1024 * 1024))
        eng2.handle_fs_events(
            r_parent["id"],
            [(FILE_ACTION_ADDED, os.path.join("child", "start_fail_takeover.bin"))],
            now_mono=50.0,
        )
        settled2 = eng2.poll_settle_once(now_mono=53.0)
        assert len(settled2) == 1
        assert settled2[0]["rule_id"] == r_parent["id"]
    finally:
        eng2.stop()


def test_engine_watcher_on_exit_clears_active_and_emits_error_status(
    isolated_data_dir: Path, tmp_path: Path
):
    d_keep = tmp_path / "keep_dir"
    d_gone = tmp_path / "gone_dir"
    d_keep.mkdir()
    d_gone.mkdir()

    r_keep = dir_watch_store.add_rule({"path": str(d_keep), "threshold_mb": 1})
    r_gone = dir_watch_store.add_rule({"path": str(d_gone), "threshold_mb": 1})

    watchers: dict[str, _FakeWatcher] = {}
    status_pushes: list[dict[str, Any]] = []

    def _factory(oe, oo, ex=None):
        w = _FakeWatcher(oe, oo, ex)
        orig = w.start

        def _start(root: str) -> bool:
            watchers[os.path.normcase(os.path.abspath(root))] = w
            return orig(root)

        w.start = _start  # type: ignore[method-assign]
        return w

    eng = DirWatchEngine(
        is_admin_fn=lambda: False,
        watcher_factory=_factory,
        on_status=status_pushes.append,
        tick_interval_s=10.0,
    )
    eng.start()
    try:
        assert eng.get_status()["active_count"] == 2
        status_pushes.clear()

        # 目录仍在但监听线程异常退出 -> active=False 且 error 非空
        watchers[os.path.normcase(os.path.abspath(str(d_keep)))].trigger_exit()
        st1 = eng.get_status()
        r1 = next(x for x in st1["rules"] if x["id"] == r_keep["id"])
        assert r1["active"] is False
        assert bool(r1["error"]) is True
        assert st1["active_count"] == 1
        assert len(status_pushes) >= 1

        # 目录被删后监听线程退出 -> active=False 且 error == "path_not_found"
        shutil.rmtree(d_gone)
        watchers[os.path.normcase(os.path.abspath(str(d_gone)))].trigger_exit()
        st2 = eng.get_status()
        r2 = next(x for x in st2["rules"] if x["id"] == r_gone["id"])
        assert r2["active"] is False
        assert r2["error"] == "path_not_found"
        assert st2["active_count"] == 0

        tick_th = eng._tick_thread
        assert tick_th is not None and tick_th.is_alive()
    finally:
        eng.stop()
    # stop() 返回后后台 tick 线程必须彻底退出，无线程泄漏
    assert not tick_th.is_alive()


# ==========================================================================
# 三、管理员精准模式（core.dir_watch_win & DirWatchEngine）
# ==========================================================================


@pytest.mark.skipif(os.name != "nt" or not win_is_admin(), reason="Requires Windows admin")
def test_real_etw_captures_short_lived_burst_and_rename_move_in_zero_leak(
    isolated_data_dir: Path, tmp_path: Path
):
    watch_dir = tmp_path / "etw_watch"
    outside_dir = tmp_path / "etw_outside"
    watch_dir.mkdir()
    outside_dir.mkdir()

    # 1) 直接验证 KernelFileEtwTracer 对短命新建碎文件 + 同盘目录外 os.replace 移入（RenamePath 0x800）
    sess_name = f"WsmcTddEtw_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    cache = ProcessInfoCache()
    tracer = KernelFileEtwTracer(cache, session_name=sess_name)
    assert tracer.start([str(watch_dir)]) is True
    try:
        assert tracer.query_session_stats()["active"] is True
        time.sleep(0.25)

        # 子测试 A：短命子进程写碎文件后立即退出
        t_burst_start = time.monotonic() - 1.0
        burst_code = (
            f"import os\n"
            f"d = r'{watch_dir}'\n"
            f"for i in range(40):\n"
            f"    with open(os.path.join(d, f'small_{{i}}.tmp'), 'wb') as f:\n"
            f"        f.write(b'S' * 16384)\n"
        )
        p_burst = subprocess.Popen([sys.executable, "-c", burst_code])
        assert p_burst.wait(timeout=15) == 0

        # 子测试 B：另一个短命子进程先在目录外写好 2.5MB 大文件，再同盘 os.replace 移入监控目录后立即退出
        moved_target = watch_dir / "moved_from_outside.bin"
        t_rename_start = time.monotonic() - 1.0
        rename_code = (
            f"import os\n"
            f"src = os.path.join(r'{outside_dir}', 'staged.bin')\n"
            f"dst = r'{moved_target}'\n"
            f"with open(src, 'wb') as f:\n"
            f"    f.write(b'R' * (2560 * 1024))\n"
            f"os.replace(src, dst)\n"
        )
        p_rename = subprocess.Popen([sys.executable, "-c", rename_code])
        assert p_rename.wait(timeout=15) == 0
        assert moved_target.is_file()

        # 主动刷出内核缓冲并轮询等待消费线程收齐
        burst_sample = str(watch_dir / "small_39.tmp")
        burst_hits: list[tuple[int, bool, float, str, str]] = []
        rename_hits: list[tuple[int, bool, float, str, str]] = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            tracer.flush()
            time.sleep(0.12)
            res_b = tracer.query_path_actors([burst_sample], since_mono=t_burst_start)
            res_r = tracer.query_path_actors([str(moved_target)], since_mono=t_rename_start)
            burst_hits = res_b.get(os.path.normcase(os.path.abspath(burst_sample)), [])
            rename_hits = res_r.get(os.path.normcase(os.path.abspath(str(moved_target))), [])
            if any(h[0] == p_burst.pid for h in burst_hits) and any(
                h[0] == p_rename.pid for h in rename_hits
            ):
                break

        # 断言短命碎文件子进程：真实 PID + python 名称 + 完整 DOS exe 路径
        b_match = [h for h in burst_hits if h[0] == p_burst.pid]
        assert b_match, f"ETW 未捕获到短命碎文件子进程 PID={p_burst.pid}, hits={burst_hits}"
        assert "python" in b_match[0][3].lower()
        assert re.match(r"^[A-Za-z]:\\", b_match[0][4]), f"exe 非完整 DOS 路径: {b_match[0][4]!r}"
        assert os.path.isfile(b_match[0][4])

        # 断言同盘改名移入子进程：验证 RenamePath 0x800 真正生效
        r_match = [h for h in rename_hits if h[0] == p_rename.pid]
        assert r_match, (
            f"ETW 未捕获到目录外 os.replace 移入子进程 PID={p_rename.pid}（疑似 RenamePath 关键字失效）, "
            f"hits={rename_hits}"
        )
        assert any(h[1] is True for h in r_match), f"改名移入事件未标为 write_intent: {r_match}"
        assert "python" in r_match[0][3].lower()
        assert re.match(r"^[A-Za-z]:\\", r_match[0][4]), f"改名进程 exe 非完整 DOS 路径: {r_match[0][4]!r}"
    finally:
        tracer.stop()

    # 停止后内核会话彻底销毁无残留，重复 stop() 幂等
    assert tracer.query_session_stats()["active"] is False
    tracer.stop()
    assert tracer.query_session_stats()["active"] is False

    # 2) 端到端 DirWatchEngine 对同盘改名移入大文件的完整结算与精准归因
    watch_e2e = tmp_path / "etw_e2e_rename"
    watch_e2e.mkdir()
    dir_watch_store.add_rule({"path": str(watch_e2e), "threshold_mb": 2, "notify": False})
    sess_e2e = f"WsmcTddEtwE2E_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    captured: list[dict[str, Any]] = []
    engine = DirWatchEngine(
        on_event=captured.append,
        settle_quiet_s=1.0,
        settle_max_hold_s=3.0,
        tick_interval_s=0.2,
        etw_session_name=sess_e2e,
    )
    engine.start()
    etw_ref = engine._etw
    try:
        assert engine.mode == "etw"
        assert etw_ref is not None and etw_ref.started
        time.sleep(0.25)

        dst_e2e = watch_e2e / "e2e_moved.bin"
        code_e2e = (
            f"import os\n"
            f"src = os.path.join(r'{outside_dir}', 'e2e_src.bin')\n"
            f"with open(src, 'wb') as f:\n"
            f"    f.write(b'M' * (2560 * 1024))\n"
            f"os.replace(src, r'{dst_e2e}')\n"
        )
        p_e2e = subprocess.Popen([sys.executable, "-c", code_e2e])
        assert p_e2e.wait(timeout=15) == 0

        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and not captured:
            time.sleep(0.15)
        assert len(captured) >= 1, "端到端引擎未结算改名移入的 2.5MB 大文件"
        ev = captured[0]
        assert ev["mode"] == "etw"
        assert ev["net_bytes"] >= 2 * 1024 * 1024
        matched = [p for p in ev["processes"] if p["pid"] == p_e2e.pid]
        assert matched, f"端到端未归因到改名移入子进程 PID={p_e2e.pid}, procs={ev['processes']}"
        assert matched[0]["confidence"] == "exact"
        assert "python" in matched[0]["name"].lower()
        assert re.match(r"^[A-Za-z]:\\", matched[0]["exe"])
    finally:
        engine.stop()

    assert etw_ref.query_session_stats()["active"] is False


@pytest.mark.skipif(os.name != "nt" or not win_is_admin(), reason="Requires Windows admin")
def test_etw_start_internal_exception_no_deadlock_and_no_session_leak(
    tmp_path: Path, monkeypatch
):
    import core.dir_watch_win as dw_win

    real_libs = _get_win_libs()
    real_adv = real_libs["adv"]
    sess_name = f"WsmcTddBoom_{os.getpid()}_{uuid.uuid4().hex[:6]}"

    # 包装 advapi32：StartTraceW 真实成功创建会话后，EnableTraceEx2 抛异常
    class _ExplodingAdv:
        def __getattr__(self, name: str):
            if name == "EnableTraceEx2":
                def _boom(*_a, **_kw):
                    raise RuntimeError("injected EnableTraceEx2 failure")

                return _boom
            return getattr(real_adv, name)

    patched_libs = dict(real_libs)
    patched_libs["adv"] = _ExplodingAdv()
    monkeypatch.setattr(dw_win, "_get_win_libs", lambda: patched_libs)

    tracer = KernelFileEtwTracer(ProcessInfoCache(), session_name=sess_name)
    result_box: list[Any] = []

    def _run_start() -> None:
        result_box.append(tracer.start([str(tmp_path)]))

    th = threading.Thread(target=_run_start, daemon=True)
    th.start()
    th.join(timeout=3.0)
    assert not th.is_alive(), "KernelFileEtwTracer.start() 发生异常时死锁超过 3 秒！"
    assert result_box == [False]
    assert tracer.started is False

    # 恢复真实 libs 核查内核会话无残留
    monkeypatch.setattr(dw_win, "_get_win_libs", lambda: real_libs)
    assert tracer.query_session_stats()["active"] is False


@pytest.mark.skipif(os.name != "nt" or not win_is_admin(), reason="Requires Windows admin")
def test_etw_unstarted_tracer_stop_never_kills_running_same_name_session(tmp_path: Path):
    sess_name = f"WsmcTddShared_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    cache = ProcessInfoCache()
    tracer_live = KernelFileEtwTracer(cache, session_name=sess_name)
    tracer_unstarted = KernelFileEtwTracer(cache, session_name=sess_name)

    assert tracer_live.start([str(tmp_path)]) is True
    try:
        assert tracer_live.query_session_stats()["active"] is True

        # 从未 start() 过的同名实例调用 stop() 绝不可误杀正在运行的同名会话
        tracer_unstarted.stop()
        tracer_unstarted.stop()

        assert tracer_live.started is True
        assert tracer_live.query_session_stats()["active"] is True

        # 进一步验证活跃会话仍可真正收到文件写入事件
        probe = tmp_path / "still_alive.tmp"
        t0 = time.monotonic() - 1.0
        p = subprocess.Popen(
            [sys.executable, "-c", f"open(r'{probe}', 'wb').write(b'OK')"]
        )
        assert p.wait(timeout=10) == 0
        hits = []
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and not hits:
            tracer_live.flush()
            time.sleep(0.1)
            res = tracer_live.query_path_actors([str(probe)], since_mono=t0)
            hits = res.get(os.path.normcase(os.path.abspath(str(probe))), [])
        assert any(h[0] == p.pid for h in hits), "未启动 tracer.stop() 破坏了活跃同名会话的事件消费！"
    finally:
        tracer_live.stop()

    assert tracer_live.query_session_stats()["active"] is False


def test_engine_admin_cross_window_continuous_write_remembers_actor(
    isolated_data_dir: Path, tmp_path: Path
):
    watch_dir = tmp_path / "cross_win"
    watch_dir.mkdir()
    rule = dir_watch_store.add_rule({"path": str(watch_dir), "threshold_mb": 2})

    stream_file = watch_dir / "continuous.bin"
    stream_file.write_bytes(b"1" * (2 * 1024 * 1024))

    # ETW 仅在第 1 窗口 t=100.0 有 Create 记录；10 秒后的第 2 窗口（since_mono >= 107）将查不到！
    fake_etw = _TimeFilteredFakeEtw(
        {
            str(stream_file): [
                (8888, True, 100.0, "streamer.exe", r"C:\Apps\streamer.exe"),
            ]
        }
    )
    holders_state = {"holders": []}

    engine = DirWatchEngine(
        is_admin_fn=lambda: True,
        watcher_factory=lambda oe, oo, ex=None: _FakeWatcher(oe, oo, ex),
        etw_factory=lambda _c: fake_etw,
        write_holders_fn=lambda _p, _c: list(holders_state["holders"]),
        settle_quiet_s=1.0,
        tick_interval_s=10.0,
    )
    engine.start()
    try:
        # 第 1 窗口：新建写 2MB 并结算
        engine.handle_fs_events(
            rule["id"], [(FILE_ACTION_ADDED, "continuous.bin")], now_mono=100.0
        )
        ev1 = engine.poll_settle_once(now_mono=102.0)
        assert len(ev1) == 1
        assert ev1[0]["processes"][0]["pid"] == 8888
        assert ev1[0]["processes"][0]["name"] == "streamer.exe"
        assert ev1[0]["processes"][0]["exe"] == r"C:\Apps\streamer.exe"
        assert ev1[0]["processes"][0]["confidence"] == "exact"

        # 10 秒后第 2 窗口：再追加 2MB，此时句柄已关闭（write_holders 返回空），
        # 且 since_mono = 112 - 5 = 107 > 100，ETW 查询必然为空
        with open(stream_file, "ab") as fh:
            fh.write(b"2" * (2 * 1024 * 1024))
        engine.handle_fs_events(
            rule["id"], [(FILE_ACTION_MODIFIED, "continuous.bin")], now_mono=112.0
        )
        ev2 = engine.poll_settle_once(now_mono=114.0)
        assert len(ev2) == 1
        assert ev2[0]["net_bytes"] == 2 * 1024 * 1024
        assert len(ev2[0]["processes"]) == 1, "跨窗口持续写入未通过归因记忆识别原写入进程"
        p2 = ev2[0]["processes"][0]
        assert p2["pid"] == 8888
        assert p2["name"] == "streamer.exe"
        assert p2["exe"] == r"C:\Apps\streamer.exe"
        assert p2["confidence"] == "exact"

        # 额外验证：通过第 1 窗口 write_holders_fn 识别的预打开文件，第 2 窗口句柄关闭后同样记住
        pre_log = watch_dir / "preopened.log"
        pre_log.write_bytes(b"0" * (100 * 1024))
        engine.handle_fs_events(
            rule["id"], [(FILE_ACTION_MODIFIED, "preopened.log")], now_mono=200.0
        )
        with open(pre_log, "ab") as fh:
            fh.write(b"A" * (2 * 1024 * 1024))
        holders_state["holders"] = [
            {
                "pid": 7777,
                "name": "daemon_logger.exe",
                "exe": r"C:\Svc\daemon_logger.exe",
                "paths": [str(pre_log)],
            }
        ]
        engine.handle_fs_events(
            rule["id"], [(FILE_ACTION_MODIFIED, "preopened.log")], now_mono=201.0
        )
        ev3 = engine.poll_settle_once(now_mono=203.0)
        assert len(ev3) == 1 and ev3[0]["processes"][0]["pid"] == 7777

        # 第 2 窗口句柄已关
        holders_state["holders"] = []
        with open(pre_log, "ab") as fh:
            fh.write(b"B" * (2 * 1024 * 1024))
        engine.handle_fs_events(
            rule["id"], [(FILE_ACTION_MODIFIED, "preopened.log")], now_mono=215.0
        )
        ev4 = engine.poll_settle_once(now_mono=217.0)
        assert len(ev4) == 1
        assert ev4[0]["processes"][0]["pid"] == 7777
        assert ev4[0]["processes"][0]["name"] == "daemon_logger.exe"
    finally:
        engine.stop()


@pytest.mark.skipif(os.name != "nt" or not win_is_admin(), reason="Requires Windows admin")
def test_real_admin_write_holders_excludes_readonly_and_collects_both_files(tmp_path: Path):
    f1 = tmp_path / "target_one.bin"
    f2 = tmp_path / "target_two.bin"
    f1.write_bytes(b"init1" * 512)
    f2.write_bytes(b"init2" * 512)

    reader = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                f"import time\n"
                f"a = open(r'{f1}', 'rb'); b = open(r'{f2}', 'rb')\n"
                f"a.read(8); b.read(8)\n"
                f"print('R_READY', flush=True)\n"
                f"time.sleep(15)\n"
            ),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    writer = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                f"import time\n"
                f"a = open(r'{f1}', 'ab'); b = open(r'{f2}', 'ab')\n"
                f"a.write(b'1111'); a.flush()\n"
                f"b.write(b'2222'); b.flush()\n"
                f"print('W_READY', flush=True)\n"
                f"time.sleep(15)\n"
            ),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert reader.stdout is not None and reader.stdout.readline().strip() == "R_READY"
        assert writer.stdout is not None and writer.stdout.readline().strip() == "W_READY"

        cache = ProcessInfoCache()
        res = find_write_holders_admin([str(f1), str(f2)], cache)
        by_pid = {r["pid"]: r for r in res}

        assert reader.pid not in by_pid, "只读进程不应被识别为写权限句柄持有者"
        assert writer.pid in by_pid, f"写进程 PID={writer.pid} 未被识别，结果={res}"

        writer_rec = by_pid[writer.pid]
        got_paths = {os.path.normcase(os.path.abspath(p)) for p in writer_rec["paths"]}
        expected_paths = {
            os.path.normcase(os.path.abspath(str(f1))),
            os.path.normcase(os.path.abspath(str(f2))),
        }
        assert got_paths == expected_paths, (
            f"写进程应同时命中全部 2 个目标文件（不能命中第 1 个就 break），实际={got_paths}"
        )
        assert "python" in writer_rec["name"].lower()
        assert writer_rec["exe"] and os.path.isfile(writer_rec["exe"])
    finally:
        reader.terminate()
        writer.terminate()
        reader.wait(timeout=5)
        writer.wait(timeout=5)


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_process_info_cache_blocks_pid_reuse_misattribution():
    cache = ProcessInfoCache()
    my_pid = os.getpid()

    # 获取当前进程的真实 (name, exe, ctime)
    live = cache._query_live(my_pid)
    assert live is not None
    real_name, real_exe, real_ctime = live
    assert real_name and real_exe and real_ctime > 0

    # 先正常预热缓存
    n_ok, e_ok = cache.resolve(my_pid, expected_ctime=real_ctime)
    assert n_ok == real_name
    assert e_ok == real_exe

    # 场景 A：期望启动时间与当前存活进程不一致 + 提供旧进程 fallback_name -> 绝不返回新进程身份
    stale_ctime = real_ctime - 10_000_000
    n_a, e_a = cache.resolve(
        my_pid, fallback_name="old_exited_writer.exe", expected_ctime=stale_ctime
    )
    assert n_a == "old_exited_writer.exe"
    assert e_a == ""
    assert n_a != real_name

    # 场景 B：不传 fallback_name 且 _fallback_names 已被新进程快照写入新进程名 ->
    # 面对旧 expected_ctime，仍绝不能把新进程的 name 或 exe 张冠李戴给旧 PID！
    cache.seed_fallback_names({my_pid: (real_name, 0, real_ctime)})
    n_b, e_b = cache.resolve(my_pid, expected_ctime=stale_ctime)
    assert e_b == "", f"PID 复用时泄露了新进程 exe: {e_b!r}"
    assert n_b != real_name, (
        f"PID 复用串号：expected_ctime={stale_ctime} 与存活进程 ctime={real_ctime} 不一致，"
        f"却把新进程名 {real_name!r} 张冠李戴给了旧 PID！"
    )

    # 场景 C：进程已退出（_query_live 返回 None）且缓存/fallback 为新进程记录 ->
    # 面对旧 expected_ctime 同样绝不能串回新进程名！
    dead_pid = 999991
    cache.record_started(dead_pid, "reused_new.exe", r"C:\New\reused_new.exe", create_time=2000)
    n_c, e_c = cache.resolve(dead_pid, expected_ctime=1000)
    assert e_c == ""
    assert n_c != "reused_new.exe", (
        f"已退出 PID 复用串号：expected_ctime=1000 却返回了 ctime=2000 的进程名 {n_c!r}"
    )

    # 场景 D：无 ctime 的旧 2 元组 fallback_names 面对显式 expected_ctime 也绝不放行串号
    cache.seed_fallback_names({my_pid: (real_name, 0)})
    n_d, e_d = cache.resolve(my_pid, expected_ctime=stale_ctime)
    assert e_d == ""
    assert n_d != real_name, (
        f"无 ctime 兜底名绕过了 expected_ctime={stale_ctime} 校验，返回了 {n_d!r}"
    )


def test_engine_admin_mixed_etw_preopened_and_readonly_scanner_filtering(
    isolated_data_dir: Path, tmp_path: Path
):
    watch_dir = tmp_path / "mix_admin"
    watch_dir.mkdir()
    rule = dir_watch_store.add_rule({"path": str(watch_dir), "threshold_mb": 2})

    f_new = watch_dir / "created.bin"
    f_pre = watch_dir / "preopen.log"
    f_pre.write_bytes(b"0" * (100 * 1024))

    fake_etw = _TimeFilteredFakeEtw(
        {
            str(f_new): [
                # 同时有 MsMpEng 只读扫盘和真实写入者（哪怕仅 Open 事件），应优先/剔除杀软
                (5001, False, 50.0, "MsMpEng.exe", r"C:\Defender\MsMpEng.exe"),
                (5002, False, 50.1, "real_app.exe", r"C:\App\real_app.exe"),
            ]
        }
    )

    engine = DirWatchEngine(
        is_admin_fn=lambda: True,
        watcher_factory=lambda oe, oo, ex=None: _FakeWatcher(oe, oo, ex),
        etw_factory=lambda _c: fake_etw,
        write_holders_fn=lambda targets, _c: [
            {
                "pid": 6003,
                "name": "preopen_svc.exe",
                "exe": r"C:\Svc\preopen_svc.exe",
                "paths": [str(f_pre)],
            }
        ]
        if any(os.path.normcase(os.path.abspath(t)) == os.path.normcase(os.path.abspath(str(f_pre))) for t in targets)
        else [],
        settle_quiet_s=1.0,
        tick_interval_s=10.0,
    )
    engine.start()
    try:
        # 先给 preopen.log 建立基线
        engine.handle_fs_events(rule["id"], [(FILE_ACTION_MODIFIED, "preopen.log")], now_mono=40.0)

        # 同一窗口：新建 1.5MB 文件（走 ETW）+ 预打开文件追加 1.5MB（走 write_holders_fn 补齐）
        f_new.write_bytes(b"N" * (1536 * 1024))
        with open(f_pre, "ab") as fh:
            fh.write(b"P" * (1536 * 1024))
        engine.handle_fs_events(
            rule["id"],
            [(FILE_ACTION_ADDED, "created.bin"), (FILE_ACTION_MODIFIED, "preopen.log")],
            now_mono=50.0,
        )
        settled = engine.poll_settle_once(now_mono=52.0)
        assert len(settled) == 1
        pids = {p["pid"]: p["name"] for p in settled[0]["processes"]}
        assert 5002 in pids and pids[5002] == "real_app.exe"
        assert 6003 in pids and pids[6003] == "preopen_svc.exe"
        assert 5001 not in pids, "只读杀软 MsMpEng.exe 在存在真实写入者时未被过滤"
    finally:
        engine.stop()


# ==========================================================================
# 四、普通权限基础模式（DirWatchEngine）
# ==========================================================================


def test_basic_mode_burst_write_uses_rolling_bg_baseline(
    isolated_data_dir: Path, tmp_path: Path
):
    watch_dir = tmp_path / "basic_burst"
    watch_dir.mkdir()
    rule = dir_watch_store.add_rule({"path": str(watch_dir), "threshold_mb": 2})

    # 初始背景基线：pid=5001 已写 10MB
    io_state = {"snap": {5001: ("burst_tool.exe", 10 * 1024 * 1024, 90001)}}
    engine = DirWatchEngine(
        is_admin_fn=lambda: False,
        watcher_factory=lambda oe, oo, ex=None: _FakeWatcher(oe, oo, ex),
        basic_holders_fn=lambda _p, _c: [],
        proc_io_fn=lambda: dict(io_state["snap"]),
        settle_quiet_s=1.0,
        bg_io_interval_s=5.0,
        tick_interval_s=10.0,
    )
    engine.start()
    try:
        # 模拟毫秒级突击写完停手：在收到第 1 批 FS 事件之前，WriteTransferCount 已涨至 15MB
        io_state["snap"] = {5001: ("burst_tool.exe", 15 * 1024 * 1024, 90001)}

        f = watch_dir / "burst.dat"
        f.write_bytes(b"B" * (3 * 1024 * 1024))
        engine.handle_fs_events(rule["id"], [(FILE_ACTION_ADDED, "burst.dat")])
        time.sleep(0.05)

        settled = engine.poll_settle_once(now_mono=time.monotonic() + 2.0)
        assert len(settled) == 1
        procs = settled[0]["processes"]
        assert len(procs) >= 1, "突击写入未能承接滚动背景 I/O 基线，导致写入进程丢失"
        assert procs[0]["pid"] == 5001
        assert procs[0]["name"] == "burst_tool.exe"
        assert procs[0]["confidence"] == "inferred"
        assert procs[0]["bytes"] == 5 * 1024 * 1024
    finally:
        engine.stop()


def test_basic_mode_short_lived_peak_capture_and_pid_reuse_ctime_isolation(
    isolated_data_dir: Path, tmp_path: Path
):
    watch_dir = tmp_path / "basic_peak"
    watch_dir.mkdir()
    rule = dir_watch_store.add_rule({"path": str(watch_dir), "threshold_mb": 2})

    # 初始基线：
    # - 6001 尚未出现（将在窗口中期出现写 5MB 后于结算前退出）
    # - 7001 是旧的高写入进程（100MB, ctime=1000），窗口内退出后被新进程（5MB, ctime=2000）复用 PID
    # - 7002 是旧写入进程（10MB, ctime=3000），窗口中期涨到 16MB 后退出，结算时被新空闲进程（100KB, ctime=4000）复用
    io_state = {
        "snap": {
            7001: ("old_giant.exe", 100 * 1024 * 1024, 1000),
            7002: ("old_writer.exe", 10 * 1024 * 1024, 3000),
        }
    }

    engine = DirWatchEngine(
        is_admin_fn=lambda: False,
        watcher_factory=lambda oe, oo, ex=None: _FakeWatcher(oe, oo, ex),
        basic_holders_fn=lambda _p, _c: [],
        proc_io_fn=lambda: dict(io_state["snap"]),
        settle_quiet_s=2.0,
        io_sample_interval_s=1.0,
        bg_io_interval_s=5.0,
        tick_interval_s=10.0,
    )
    engine.start()
    try:
        # 强制使用可控时间戳，避开背景基线单调钟差值干扰：先清空背景基线，由首事件采样 io_before
        engine._bg_io_snap = None

        f1 = watch_dir / "part1.bin"
        f1.write_bytes(b"1" * (1 * 1024 * 1024))
        engine.handle_fs_events(rule["id"], [(FILE_ACTION_ADDED, "part1.bin")], now_mono=100.0)

        # 窗口中期（t=102.0 >= io_sample_interval_s）：
        # 短命进程 6001 写入 5MB；旧进程 7002 写入涨到 16MB（增量 6MB）
        io_state["snap"] = {
            6001: ("short_ephemeral.exe", 5 * 1024 * 1024, 10001),
            7001: ("old_giant.exe", 100 * 1024 * 1024, 1000),
            7002: ("old_writer.exe", 16 * 1024 * 1024, 3000),
        }
        f2 = watch_dir / "part2.bin"
        f2.write_bytes(b"2" * (2 * 1024 * 1024))
        engine.handle_fs_events(rule["id"], [(FILE_ACTION_ADDED, "part2.bin")], now_mono=102.0)

        # 结算前：
        # - 6001 已彻底退出（不在 io_after 中）
        # - 7001 被新进程复用（ctime=2000，写 5MB，绝不能减去旧进程的 100MB）
        # - 7002 被新空闲进程复用（ctime=4000，写 100KB，旧进程 7002 的 6MB 峰值应保留且不串名）
        io_state["snap"] = {
            7001: ("reused_new_writer.exe", 5 * 1024 * 1024, 2000),
            7002: ("reused_idle.exe", 100 * 1024, 4000),
        }
        settled = engine.poll_settle_once(now_mono=105.0)
        assert len(settled) == 1
        by_pid = {p["pid"]: p for p in settled[0]["processes"]}

        # 1) 窗口内短命进程 6001 必须靠峰值快照被捕获
        assert 6001 in by_pid, f"窗口内退出短命进程 6001 未被峰值捕捉，结果={settled[0]['processes']}"
        assert by_pid[6001]["name"] == "short_ephemeral.exe"
        assert by_pid[6001]["bytes"] == 5 * 1024 * 1024
        assert by_pid[6001]["confidence"] == "inferred"

        # 2) PID 复用（7001）：不误减旧进程 100MB 基线，准确算出新进程 5MB
        assert 7001 in by_pid, f"PID 复用新进程 7001 被误减旧基线导致漏检，结果={settled[0]['processes']}"
        assert by_pid[7001]["name"] == "reused_new_writer.exe"
        assert by_pid[7001]["bytes"] == 5 * 1024 * 1024

        # 3) PID 复用（7002）：旧进程 6MB 峰值保留且不把新空闲进程名串上去
        assert 7002 in by_pid, f"旧进程 7002 峰值丢失，结果={settled[0]['processes']}"
        assert by_pid[7002]["name"] == "old_writer.exe"
        assert by_pid[7002]["bytes"] == 6 * 1024 * 1024
    finally:
        engine.stop()


# ==========================================================================
# 五、后端服务、数据迁移、卸载联动与托盘（backend & core.store）
# ==========================================================================


def test_backend_toggle_string_false_invalid_limit_and_clear_syncs_last_event(
    isolated_data_dir: Path, tmp_path: Path
):
    d1 = tmp_path / "svc_d1"
    d2 = tmp_path / "svc_d2"
    d1.mkdir()
    d2.mkdir()

    svc = create_backend_service(
        port=0,
        enable_trigger_engine=False,
        enable_dir_watch=True,
    )
    # 替换为可控轻量引擎（不启动真实 OS 线程/ETW），专注测后端调度与内存联动
    svc.dir_watch.stop()
    svc.dir_watch = DirWatchEngine(
        is_admin_fn=lambda: False,
        watcher_factory=lambda oe, oo, ex=None: _FakeWatcher(oe, oo, ex),
        basic_holders_fn=lambda _p, _c: [],
        proc_io_fn=lambda: {},
        on_event=svc._on_dir_watch_event,
        on_status=svc._on_dir_watch_status,
        settle_quiet_s=1.0,
        tick_interval_s=10.0,
    )
    svc.dir_watch.start()
    try:
        r1 = svc.scheduler.dispatch(
            "dirwatch.rules_add", {"path": str(d1), "threshold_mb": 1}
        )["data"]["rule"]
        r2 = svc.scheduler.dispatch(
            "dirwatch.rules_add", {"path": str(d2), "threshold_mb": 1}
        )["data"]["rule"]

        # 1) rules_toggle 传入字符串 "false"/"0"/"no"/"off" 必须解析为 False
        for false_str in ("false", "FALSE", "0", "no", "off"):
            res = svc.scheduler.dispatch(
                "dirwatch.rules_toggle", {"id": r1["id"], "enabled": false_str}
            )
            assert res["ok"] is True
            assert res["data"]["rule"]["enabled"] is False, f"{false_str!r} 被误解析为 True"
        res_on = svc.scheduler.dispatch(
            "dirwatch.rules_toggle", {"id": r1["id"], "enabled": "true"}
        )
        assert res_on["data"]["rule"]["enabled"] is True

        # 2) 为 r1、r2 各触发一次真实结算，填充内存 last_event 与磁盘记录
        (d1 / "a.bin").write_bytes(b"A" * (2 * 1024 * 1024))
        (d2 / "b.bin").write_bytes(b"B" * (2 * 1024 * 1024))
        svc.dir_watch.handle_fs_events(r1["id"], [(FILE_ACTION_ADDED, "a.bin")], now_mono=10.0)
        svc.dir_watch.handle_fs_events(r2["id"], [(FILE_ACTION_ADDED, "b.bin")], now_mono=10.0)
        settled = svc.dir_watch.poll_settle_once(now_mono=13.0)
        assert len(settled) == 2

        st_before = {r["id"]: r for r in svc.scheduler.dispatch("dirwatch.status", {})["data"]["rules"]}
        assert st_before[r1["id"]]["last_event"] is not None
        assert st_before[r2["id"]]["last_event"] is not None

        # 3) events_list 传入各种非法 limit 绝不崩溃
        for bad_limit in ("abc", -1, -999, 0, "nan", "inf", None, ""):
            ev_res = svc.scheduler.dispatch("dirwatch.events_list", {"limit": bad_limit})
            assert ev_res["ok"] is True, f"limit={bad_limit!r} 导致接口异常: {ev_res}"
            assert ev_res["data"]["count"] == 2

        # 4) events_clear 按 rule_id 清空必须同步清空内存对应 rule["last_event"]，且不误清其他规则
        clr1 = svc.scheduler.dispatch("dirwatch.events_clear", {"rule_id": r1["id"]})
        assert clr1["ok"] is True and clr1["data"]["removed"] == 1
        st_mid = {r["id"]: r for r in svc.scheduler.dispatch("dirwatch.status", {})["data"]["rules"]}
        assert st_mid[r1["id"]]["last_event"] is None, "events_clear 未清空引擎内存中的 rule.last_event"
        assert st_mid[r2["id"]]["last_event"] is not None

        # 5) events_clear 清空全部必须清空剩余 last_event 与 unread_count
        clr_all = svc.scheduler.dispatch("dirwatch.events_clear", {})
        assert clr_all["ok"] is True and clr_all["data"]["removed"] == 1
        st_end = svc.scheduler.dispatch("dirwatch.status", {})["data"]
        assert st_end["unread_count"] == 0
        assert all(r["last_event"] is None for r in st_end["rules"])
    finally:
        svc.stop()


def test_switch_data_root_migrates_dirwatch_files_reloads_engine_and_uninstall_stops(
    tmp_path: Path, monkeypatch
):
    old_root = tmp_path / "data_old"
    new_root = tmp_path / "data_new"
    watch_dir = tmp_path / "watched_folder"
    old_root.mkdir()
    new_root.mkdir()
    watch_dir.mkdir()

    store.set_data_root_for_tests(str(old_root))

    r = dir_watch_store.add_rule({"path": str(watch_dir), "threshold_mb": 33, "note": "迁移验证"})
    dir_watch_store.append_event(
        {
            "rule_id": r["id"],
            "watch_path": str(watch_dir),
            "net_bytes": 40 * 1024 * 1024,
        }
    )
    assert (old_root / "dir_watch.json").is_file()
    assert (old_root / "dir_watch_events.json").is_file()

    svc = create_backend_service(
        port=0,
        enable_trigger_engine=False,
        enable_dir_watch=True,
    )
    svc.dir_watch.stop()
    svc.dir_watch = DirWatchEngine(
        is_admin_fn=lambda: False,
        watcher_factory=lambda oe, oo, ex=None: _FakeWatcher(oe, oo, ex),
        tick_interval_s=10.0,
    )
    svc.dir_watch.start()

    reload_calls: list[int] = []
    orig_reload = svc.dir_watch.reload_rules

    def _spy_reload():
        reload_calls.append(1)
        return orig_reload()

    monkeypatch.setattr(svc.dir_watch, "reload_rules", _spy_reload)

    try:
        res = svc.scheduler.dispatch("settings.switch_data_root", {"path": str(new_root)})
        assert res["ok"] is True, f"switch_data_root 失败: {res}"
        actual_new_root = Path(res["data"]["app_data_dir"])
        assert actual_new_root.is_dir()
        assert os.path.normcase(str(actual_new_root)) != os.path.normcase(str(old_root))

        # 新数据根下必须完整迁移 dir_watch.json 与 dir_watch_events.json
        assert (actual_new_root / "dir_watch.json").is_file(), (
            f"dir_watch.json 未随 switch_data_root 迁移至 {actual_new_root}"
        )
        assert (actual_new_root / "dir_watch_events.json").is_file(), (
            f"dir_watch_events.json 未随 switch_data_root 迁移至 {actual_new_root}"
        )

        rules_after = dir_watch_store.list_rules()
        events_after = dir_watch_store.list_events()
        assert len(rules_after) == 1 and rules_after[0]["note"] == "迁移验证"
        assert len(events_after) == 1 and events_after[0]["net_bytes"] == 40 * 1024 * 1024

        # 后端必须自动重载 dir_watch 引擎
        assert len(reload_calls) >= 1, "switch_data_root 后未触发 dir_watch.reload_rules()"

        # 直接调用 core.store.switch_data_root 再迁移一次同样完整带走两个文件
        third_root = tmp_path / "data_third"
        third_root.mkdir()
        info2 = store.switch_data_root(str(third_root))
        actual_third = Path(info2["app_data_dir"])
        assert (actual_third / "dir_watch.json").is_file()
        assert (actual_third / "dir_watch_events.json").is_file()
        assert len(dir_watch_store.list_rules()) == 1
        assert len(dir_watch_store.list_events()) == 1

        # 卸载联动：uninstall.wipe 必须停止 dir_watch 引擎释放句柄/会话
        assert svc.dir_watch.running is True
        monkeypatch.setattr(
            "core.win_task.query_task_status",
            lambda: {"installed": False},
        )
        wipe_res = svc.scheduler.dispatch("uninstall.wipe", {"delete_data": False})
        assert wipe_res["ok"] is True
        assert svc.dir_watch.running is False, "uninstall.wipe 未停止 dir_watch 引擎"
    finally:
        svc.stop()


def test_multiple_backend_services_use_distinct_isolated_etw_session_names():
    svc1 = create_backend_service(
        port=0, enable_trigger_engine=False, enable_dir_watch=True
    )
    svc2 = create_backend_service(
        port=0, enable_trigger_engine=False, enable_dir_watch=True
    )
    try:
        assert svc1.dir_watch is not None and svc2.dir_watch is not None
        s1 = svc1.dir_watch._etw_session_name
        s2 = svc2.dir_watch._etw_session_name
        assert s1 != DEFAULT_ETW_SESSION_NAME, "测试环境下 BackendService 不应占用默认全局 ETW 会话名"
        assert s2 != DEFAULT_ETW_SESSION_NAME
        assert s1 != s2, "多个 BackendService 实例共享了同一 ETW 会话名，存在互杀风险"
    finally:
        svc1.stop()
        svc2.stop()


def test_tray_controller_headless_balloon_and_singleton_notify_struct():
    tray = TrayController(headless=True)
    tray.start()
    tray.update_watch_text("目录监控：2 个活跃")
    tray.update_tooltip("WhoShitsOnMyC Test")
    assert tray.show_balloon("目录增长", "测试内容") is False
    tray.stop()

    cls1 = _get_notify_icon_data_cls()
    cls2 = _get_notify_icon_data_cls()
    assert cls1 is cls2, "_get_notify_icon_data_cls() 每次返回不同结构体类"
    field_names = {name for name, _ctype in cls1._fields_}
    assert {"cbSize", "hWnd", "uFlags", "szTip", "szInfo", "szInfoTitle", "dwInfoFlags"}.issubset(
        field_names
    )


# ==========================================================================
# 六、前端静态合约、CSS 主题变量、多层 dialog 与 i18n/无障碍校验
# ==========================================================================


class _MiniDomNode:
    def __init__(self, tag: str, attrs: dict[str, str], parent: _MiniDomNode | None) -> None:
        self.tag = tag.lower()
        self.attrs = {k.lower(): (v if v is not None else "") for k, v in attrs.items()}
        self.parent = parent
        self.children: list[_MiniDomNode] = []
        self.texts: list[str] = []

    def iter_all(self):
        yield self
        for c in self.children:
            yield from c.iter_all()

    def by_id(self, elem_id: str) -> _MiniDomNode | None:
        for n in self.iter_all():
            if n.attrs.get("id") == elem_id:
                return n
        return None

    def has_class(self, cls: str) -> bool:
        return cls in self.attrs.get("class", "").split()

    def direct_text(self) -> str:
        return "".join(self.texts).strip()


class _MiniHtmlParser(HTMLParser):
    _VOID_TAGS = frozenset(
        ("meta", "link", "input", "br", "hr", "img", "path", "circle", "rect", "line", "source")
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _MiniDomNode("document", {}, None)
        self._stack: list[_MiniDomNode] = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = _MiniDomNode(tag, dict(attrs), self._stack[-1])
        self._stack[-1].children.append(node)
        if tag.lower() not in self._VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = _MiniDomNode(tag, dict(attrs), self._stack[-1])
        self._stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        for i in range(len(self._stack) - 1, 0, -1):
            if self._stack[i].tag == t:
                del self._stack[i:]
                break

    def handle_data(self, data: str) -> None:
        self._stack[-1].texts.append(data)


def _parse_html(path: Path) -> _MiniDomNode:
    parser = _MiniHtmlParser()
    parser.feed(path.read_text(encoding="utf-8"))
    return parser.root


def test_frontend_side_action_row_icon_buttons_and_a11y_contract():
    doc = _parse_html(WEB_DIR / "index.html")
    action_rows = [n for n in doc.iter_all() if n.has_class("side-action-row")]
    assert len(action_rows) == 1
    row = action_rows[0]

    btn_ids = ["settingsBtn", "scheduleBtn", "dirWatchBtn"]
    btns = [row.by_id(bid) for bid in btn_ids]
    assert all(b is not None for b in btns), "side-action-row 缺少设置/定时/目录监控按钮之一"

    # 不得存在旧的 .settings-side-label 文字标签
    labels = [n for n in row.iter_all() if n.has_class("settings-side-label")]
    assert labels == [], "侧栏三按钮应为纯图标，不应残留 .settings-side-label"

    for bid, btn in zip(btn_ids, btns):
        assert btn is not None and btn.tag == "button"
        assert btn.attrs.get("aria-label", "").strip(), f"#{bid} 缺少 aria-label"
        assert btn.attrs.get("data-i18n-aria-label", "").strip(), f"#{bid} 缺少 data-i18n-aria-label"
        assert btn.attrs.get("data-i18n-title", "").strip(), f"#{bid} 缺少 data-i18n-title"
        assert btn.direct_text() == "", f"#{bid} 应为纯图标按钮，不应有直接文本"
        # 不应包含带可见文字的 span（仅允许 aria-hidden 的状态圆点）
        for sp in [n for n in btn.iter_all() if n.tag == "span"]:
            assert sp.attrs.get("aria-hidden") == "true" and sp.direct_text() == ""
        svgs = [n for n in btn.iter_all() if n.tag == "svg"]
        assert len(svgs) == 1, f"#{bid} 应含 1 个 <svg>"
        assert svgs[0].attrs.get("aria-hidden") == "true", f"#{bid} 内部 <svg> 缺少 aria-hidden='true'"

    # 定时按钮不再使用旧闹钟路径 M2.22 2.47
    sched_btn = row.by_id("scheduleBtn")
    assert sched_btn is not None
    sched_paths = [n.attrs.get("d", "") for n in sched_btn.iter_all() if n.tag == "path"]
    assert all("M2.22 2.47" not in d for d in sched_paths), "定时按钮仍在使用旧闹钟图标路径 M2.22 2.47"


def test_frontend_dirwatch_dialog_native_html_and_a11y_contract():
    doc = _parse_html(WEB_DIR / "index.html")
    dlg = doc.by_id("dirWatchDialog")
    assert dlg is not None
    assert dlg.tag == "dialog", "#dirWatchDialog 必须是原生 <dialog> 元素"
    assert "role" not in dlg.attrs, "原生 <dialog> 不应冗余声明 role='dialog'"
    assert "aria-modal" not in dlg.attrs, "原生 <dialog> 不应冗余声明 aria-modal"
    assert dlg.attrs.get("aria-labelledby") == "dirWatchDialogTitle"
    assert dlg.by_id("dirWatchDialogTitle") is not None

    # tablist 必须带 data-i18n-aria-label 且两个 tab/tabpanel 关联完整
    tablists = [n for n in dlg.iter_all() if n.attrs.get("role") == "tablist"]
    assert len(tablists) == 1
    assert tablists[0].attrs.get("data-i18n-aria-label", "").strip() != ""
    assert tablists[0].attrs.get("aria-label", "").strip() != ""

    tab_rules = dlg.by_id("dirWatchTabRules")
    tab_events = dlg.by_id("dirWatchTabEvents")
    pane_rules = dlg.by_id("dirWatchPaneRules")
    pane_events = dlg.by_id("dirWatchPaneEvents")
    assert tab_rules and tab_events and pane_rules and pane_events
    assert tab_rules.attrs.get("aria-controls") == "dirWatchPaneRules"
    assert tab_events.attrs.get("aria-controls") == "dirWatchPaneEvents"
    assert pane_rules.attrs.get("role") == "tabpanel"
    assert pane_rules.attrs.get("aria-labelledby") == "dirWatchTabRules"
    assert pane_events.attrs.get("role") == "tabpanel"
    assert pane_events.attrs.get("aria-labelledby") == "dirWatchTabEvents"

    # 弹窗内提示条 #dirWatchNotice
    notice = dlg.by_id("dirWatchNotice")
    assert notice is not None, "#dirWatchDialog 缺少弹窗内提示条 #dirWatchNotice"
    assert notice.by_id("dirWatchNoticeText") is not None
    assert notice.by_id("dirWatchNoticeCloseBtn") is not None
    assert notice.attrs.get("aria-live") == "polite"


def test_frontend_dirwatch_css_zero_undefined_variables_in_light_and_dark():
    css_text = (WEB_DIR / "style.css").read_text(encoding="utf-8")

    # 解析浅色 (:root / [data-theme="light"]) 与暗色 ([data-theme="dark"]) 定义的全部变量
    m_light = re.search(r":root,\s*\[data-theme=\"light\"\]\s*\{([^}]*)\}", css_text, re.S)
    m_dark = re.search(r"\[data-theme=\"dark\"\]\s*\{([^}]*)\}", css_text, re.S)
    assert m_light and m_dark, "未在 style.css 中找到浅/暗色主题变量块"

    light_vars = set(re.findall(r"(--[a-zA-Z0-9_-]+)\s*:", m_light.group(1)))
    dark_vars = set(re.findall(r"(--[a-zA-Z0-9_-]+)\s*:", m_dark.group(1)))
    # 暗色会继承 :root 变量，所以暗色实际有效集合 = light_vars | dark_vars
    defined_vars = light_vars | dark_vars

    # 提取目录监控新增样式区块（含 .side-action-row/.side-watch-dot 与末尾目录监控弹窗区）
    dw_marker = css_text.find("/* ---- 目录监控")
    assert dw_marker != -1, "未在 style.css 中找到目录监控样式区块"
    dw_css = css_text[dw_marker:]

    side_match = re.search(r"\.side-action-row\s*\{.*?(?=\.foot-btns|\Z)", css_text, re.S)
    side_css = side_match.group(0) if side_match else ""
    combined = side_css + "\n" + dw_css

    # 1) 零引用未定义变量 --muted / --green / --red
    for forbidden_var in ("--muted", "--green", "--red"):
        assert f"var({forbidden_var}" not in combined, (
            f"目录监控样式引用了未定义 CSS 变量 {forbidden_var}"
        )

    # 2) 目录监控样式内所有 var(--xxx) 都必须存在于主题变量定义中
    used_vars = set(re.findall(r"var\(\s*(--[a-zA-Z0-9_-]+)", combined))
    missing_vars = sorted(used_vars - defined_vars)
    assert missing_vars == [], f"目录监控样式引用了未定义的主题 CSS 变量: {missing_vars}"

    # 3) 预览页中也同步检查不引入未定义变量
    preview_file = PREVIEW_DIR / "1.2.1-preview.html"
    if preview_file.is_file():
        pv_text = preview_file.read_text(encoding="utf-8")
        for forbidden_var in ("--muted", "--green", "--red"):
            assert f"var({forbidden_var}" not in pv_text, (
                f"preview/1.2.1-preview.html 引用了未定义变量 {forbidden_var}"
            )


def test_frontend_ai_collab_multilayer_dialog_and_app_escape_contract():
    shared_js_dir = REPO_ROOT / "web_shared" / "js"
    ai_js = (shared_js_dir / "ai_collab.js").read_text(encoding="utf-8")

    # 1) _MODAL_IDS 包含 "dirWatchDialog" 且在 "pathPickerDialog" 之后
    m_ids = re.search(r"const\s+_MODAL_IDS\s*=\s*\[(.*?)\];", ai_js, re.S)
    assert m_ids, "ai_collab.js 中未找到 _MODAL_IDS"
    modal_ids = re.findall(r'["\']([^"\']+)["\']', m_ids.group(1))
    assert "pathPickerDialog" in modal_ids
    assert "dirWatchDialog" in modal_ids
    assert modal_ids.index("dirWatchDialog") > modal_ids.index("pathPickerDialog"), (
        f"dirWatchDialog 必须排在 pathPickerDialog 之后，当前顺序: {modal_ids[:6]}"
    )

    # 2) 不再使用单节点 querySelector("dialog[open]")
    assert not re.search(r'\.querySelector\(\s*["\']dialog\[open\]["\']\s*\)', ai_js), (
        "ai_collab.js 仍使用单节点 querySelector('dialog[open]')，多层 dialog 同开时会遮挡顶层"
    )
    assert "querySelectorAll(\"dialog[open]\")" in ai_js or "querySelectorAll('dialog[open]')" in ai_js

    # 3) app.js 全局 Escape 监听跳过打开中的 #dirWatchDialog
    app_js = (shared_js_dir / "app.js").read_text(encoding="utf-8")
    m_esc = re.search(
        r'document\.addEventListener\(\s*["\']keydown["\'].*?e\.key\s*===\s*["\']Escape["\']\s*\)\s*\{(.*?)\n\s*\}\s*\);',
        app_js,
        re.S,
    )
    assert m_esc, "app.js 中未找到全局 Escape 监听"
    esc_body = m_esc.group(1)
    assert "#dirWatchDialog" in esc_body, "app.js 全局 Escape 监听未检查 #dirWatchDialog"
    assert re.search(r"dwDlg\s*&&\s*dwDlg\.open\)\s*return", esc_body) or re.search(
        r"#dirWatchDialog.*?\.open.*?return", esc_body, re.S
    ), "app.js 全局 Escape 监听在 #dirWatchDialog 打开时未直接 return"


def _extract_i18n_keys(i18n_js: str) -> tuple[set[str], set[str]]:
    """从 web/js/i18n.js 的 I18N = { zh: {...}, en: {...} } 中提取中英文键集合。"""
    m_zh = re.search(r"\bzh\s*:\s*\{", i18n_js)
    m_en = re.search(r"\n  en\s*:\s*\{", i18n_js)
    assert m_zh and m_en, "未能定位 I18N.zh 与 I18N.en 块"

    def _find_matching_brace(text: str, open_pos: int) -> str:
        depth = 0
        in_str: str | None = None
        escaped = False
        i = open_pos
        n = len(text)
        while i < n:
            ch = text[i]
            if in_str is not None:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == in_str:
                    in_str = None
            else:
                if ch in ('"', "'", "`"):
                    in_str = ch
                elif ch == "/" and i + 1 < n and text[i + 1] == "/":
                    nl = text.find("\n", i)
                    i = n if nl < 0 else nl
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        return text[open_pos + 1 : i]
            i += 1
        raise AssertionError("花括号未闭合")

    zh_body = _find_matching_brace(i18n_js, m_zh.end() - 1)
    en_body = _find_matching_brace(i18n_js, m_en.end() - 1)
    key_pat = re.compile(r"^\s{4}([A-Za-z_][A-Za-z0-9_]*)\s*:", re.M)
    return set(key_pat.findall(zh_body)), set(key_pat.findall(en_body))


def test_frontend_i18n_100_percent_coverage_and_dirwatch_js_no_innerhtml():
    shared_js_dir = REPO_ROOT / "web_shared" / "js"
    i18n_js = (shared_js_dir / "i18n.js").read_text(encoding="utf-8")
    zh_keys, en_keys = _extract_i18n_keys(i18n_js)
    assert len(zh_keys) > 100 and len(en_keys) > 100

    # 确保 i18n.js 确实同步更新 data-i18n-aria-label
    assert "data-i18n-aria-label" in i18n_js

    # 1) 收集 web/index.html 全部 data-i18n* 键
    html_text = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    html_keys = set(
        re.findall(
            r'data-i18n(?:-(?:title|aria-label|placeholder))?="([A-Za-z0-9_]+)"',
            html_text,
        )
    )
    assert html_keys, "未从 web/index.html 提取到任何 i18n 键"

    # 2) 收集 web_shared/js/dirwatch.js 全部 t("...") / t('...') 键
    dw_js = (shared_js_dir / "dirwatch.js").read_text(encoding="utf-8")
    dw_keys = set(re.findall(r'\bt\(\s*["\']([A-Za-z0-9_]+)["\']', dw_js))
    assert dw_keys, "未从 web_shared/js/dirwatch.js 提取到任何 i18n 键"

    all_used = html_keys | dw_keys
    missing_zh = sorted(all_used - zh_keys)
    missing_en = sorted(all_used - en_keys)
    assert missing_zh == [], f"以下 i18n 键在 I18N.zh 中缺失: {missing_zh}"
    assert missing_en == [], f"以下 i18n 键在 I18N.en 中缺失: {missing_en}"

    # 3) web_shared/js/dirwatch.js 禁止任何 innerHTML / outerHTML / insertAdjacentHTML
    assert not re.search(r"\b(?:innerHTML|outerHTML|insertAdjacentHTML)\b", dw_js), (
        "web_shared/js/dirwatch.js 存在禁止使用的 innerHTML/outerHTML/insertAdjacentHTML"
    )


def test_frontend_tab_isolation_no_growth_toast_unified_backdrop_panel_size_and_exit_warns():
    shared_js_dir = REPO_ROOT / "web_shared" / "js"
    app_js = (shared_js_dir / "app.js").read_text(encoding="utf-8")
    settings_js = (WEB_DIR / "js" / "settings.js").read_text(encoding="utf-8")
    dw_js = (shared_js_dir / "dirwatch.js").read_text(encoding="utf-8")
    css_text = (WEB_DIR / "style.css").read_text(encoding="utf-8")
    html_text = (WEB_DIR / "index.html").read_text(encoding="utf-8")

    # 1) 设置页页签绑定与切换必须限定在 #settingsOverlay，严禁全局 .settings-tab 劫持目录监控页签
    assert not re.search(r'querySelectorAll\(\s*["\']\.settings-tab["\']\s*\)', app_js), (
        "app.js 不得使用全文档 .settings-tab 选择器覆盖其它弹窗页签"
    )
    assert not re.search(r'querySelectorAll\(\s*["\']\.settings-tab["\']\s*\)', settings_js), (
        "settings.js 不得使用全文档 .settings-tab 选择器影响其它弹窗页签"
    )

    # 2) 目录监控收到 dir-watch-event 不再弹 toast 污染，仅变红点
    m_ev = re.search(r'event\s*===\s*["\']dir-watch-event["\'](.*?)else if', dw_js, re.S)
    assert m_ev, "未在 dirwatch.js 中找到 dir-watch-event 分支"
    assert not re.search(r"\btoast[A-Za-z]*\s*\(", m_ev.group(1)), (
        "目录监控新增长事件不得弹出 toast，仅应将监控图标变为红点"
    )

    # 3) 设置/定时/监控遮罩深浅度统一使用 --backdrop: rgba(0, 0, 0, 0.35)
    assert "--backdrop: rgba(0, 0, 0, 0.35)" in css_text
    assert re.search(r"\.overlay\s*\{[^}]*background:\s*var\(--backdrop\)", css_text, re.S)
    assert re.search(r"dialog::backdrop\s*\{[^}]*background:\s*var\(--backdrop\)", css_text, re.S)
    assert re.search(
        r"dialog\.dirwatch-dialog::backdrop\s*\{[^}]*background:\s*var\(--backdrop\)",
        css_text,
        re.S,
    )

    # 4) 自动扫描任务与目录监控弹窗尺寸均与设置页固定同宽同高（720x640）
    assert re.search(
        r"\.panel-card\s*\{[^}]*width:\s*min\(720px,\s*96vw\);[^}]*height:\s*min\(640px,\s*90vh\);",
        css_text,
        re.S,
    )
    assert 'class="panel-card schedule-card"' in html_text
    assert 'id="dirWatchDialog" class="panel-card dirwatch-dialog"' in html_text

    # 5) 退出模式为“退出软件”时的托盘依赖提醒覆盖：设置页 + 退出选择弹窗 + 定时弹窗 + 监控弹窗
    assert 'id="closeActionSettingWarn"' in html_text
    assert 'id="schedWarnBanner"' in html_text and 'id="schedSwitchTrayBtn"' in html_text
    assert 'id="dirWatchExitWarnBanner"' in html_text and 'id="dwSwitchTrayBtn"' in html_text
    assert "closeChoiceExitWarnDetail" in settings_js and "_countEnabledDirWatch" in settings_js
    assert "refreshDirWatchExitBanner" in dw_js and "switchCloseActionToTray" in settings_js

    # 6) 监控记录具备写入程序筛选、时间范围/时间搜索、多条件清理面板与设置页柔和悬停反馈
    assert 'id="dwEventProcSel"' in html_text
    assert 'id="dwEventTimePresetSel"' in html_text
    assert 'id="dwEventDateFrom"' in html_text and 'id="dwEventDateTo"' in html_text
    assert 'id="dwEventTimeQuery"' in html_text
    assert 'id="dwEventsLoadMoreBtn"' in html_text
    assert 'id="dwClearPanel"' in html_text
    assert 'id="dwClearRuleSel"' in html_text
    assert 'id="dwClearKeepInput"' in html_text and 'id="dwClearDaysInput"' in html_text
    assert 'id="dwClearDateFrom"' in html_text and 'id="dwClearDateTo"' in html_text
    assert 'id="dwClearPreview"' in html_text and 'id="dwClearConfirmBtn"' in html_text
    assert ".settings-card .settings-field:not(.settings-field-static):hover" in css_text
    assert ".settings-card .perf-row:hover" in css_text
    assert "settings-field-static" in html_text and "settings-divider" in html_text
    # .dw-pane 采用 flex: 1 0 auto（无 min-height: 0），保留滚动区底部留白
    m_pane = re.search(r"\.dw-pane\s*\{([^}]*)\}", css_text, re.S)
    assert m_pane and "flex: 1 0 auto;" in m_pane.group(1) and "min-height: 0" not in m_pane.group(1)
    # 清理面板空日期短路不标红、托盘切换等待异步 settings-applied
    assert 't("dirWatchClearSelectDate")' in dw_js
    assert "waitSettingsApplied" in settings_js.split("async function switchCloseActionToTray")[1].split("\nfunction ")[0]


def test_engine_partial_clear_syncs_exact_unread_count(isolated_data_dir: Path, tmp_path: Path):
    """验证局部按条件清理后，引擎内存中未读事件计数按实际存活事件 ID 精确同步。"""
    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()
    ra = dir_watch_store.add_rule({"path": str(dir_a), "threshold_mb": 1, "notify": False})
    rb = dir_watch_store.add_rule({"path": str(dir_b), "threshold_mb": 1, "notify": False})

    engine = DirWatchEngine(
        is_admin_fn=lambda: False,
        watcher_factory=lambda on_ev, on_ov, on_ex=None: _FakeWatcher(on_ev, on_ov, on_ex),
        basic_holders_fn=lambda _p, _c: [],
        proc_io_fn=lambda: {},
        settle_quiet_s=0.05,
        settle_max_hold_s=0.2,
        tick_interval_s=0.5,
    )
    engine.start()
    try:
        # 构造 1 条旧已读事件（已在盘上但未在 _unread_events）+ 2 条未读事件（分属 dir_a 与 dir_b）
        old_ev = dir_watch_store.append_event(
            {"id": "old_read", "rule_id": ra["id"], "watch_path": str(dir_a), "timestamp": 1000.0, "net_bytes": 1024}
        )
        ev_a = engine._finalize_job(
            {
                "rule_id": ra["id"],
                "rule": ra,
                "mode": "basic",
                "net_bytes": 2 * 1024 * 1024,
                "written_bytes": 2 * 1024 * 1024,
                "overflowed": False,
                "pos_items": [("a.bin", 2 * 1024 * 1024)],
                "started_mono": 1.0,
                "io_before": None,
                "io_peak": {},
            },
            now_mono=2.0,
        )
        ev_b = engine._finalize_job(
            {
                "rule_id": rb["id"],
                "rule": rb,
                "mode": "basic",
                "net_bytes": 3 * 1024 * 1024,
                "written_bytes": 3 * 1024 * 1024,
                "overflowed": False,
                "pos_items": [("b.bin", 3 * 1024 * 1024)],
                "started_mono": 2.0,
                "io_before": None,
                "io_peak": {},
            },
            now_mono=3.0,
        )
        assert ev_a and ev_b and old_ev
        assert engine.get_status()["unread_count"] == 2

        # 仅清理 dir_a 的全部记录：剩余 1 条未读（ev_b），unread_count 必须精确降至 1
        pruned = dir_watch_store.prune_events_by_policy(rule_id=ra["id"], mode="all")
        st = engine.clear_cached_events(rule_id=ra["id"], remaining_events=pruned["remaining_events"])
        assert st["unread_count"] == 1
        by_id = {r["id"]: r for r in st["rules"]}
        assert by_id[ra["id"]]["last_event"] is None
        assert by_id[rb["id"]]["last_event"]["id"] == ev_b["id"]
    finally:
        engine.stop()
