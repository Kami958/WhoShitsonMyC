"""全仓能力复用与重复实现收口 TDD 回归测试集。

覆盖审计报告中的核心高/中/低风险缺陷，确保先红后绿、零口径漂移：
1. store.apply_settings 布尔字符串解析（"false"/"0" 绝不翻转成 True）
2. 统一重解析点判断与 wipe_app_data / snapshots_store 遇 Windows 目录联接安全防线
3. 反查链接后端权威 managed 字段与前端 linkIsManaged 校验
4. 反查链接扫盘复用 store.resolve_scan_params（按盘参数与机械盘单线程保护）
5. 高危确认窗彻底移除现场扫目录代码（快照命中给精确值，未命中目录明确提示）
6. 后端 snapshots.list 权威 display_size / pinned 与 Node CLI 零 0B 误报 + 后端原生 sort/limit
7. logsync 联动 settings_schema 审计全部非 UI 设置（含安全开关）
8. links.list / links.history 复用 winmsgs 完整损坏恢复提示
9. 前后端设置边界（Toast 20/60/30/120、主题 light、hover_min 10）与快照大小写不敏感归一
10. 统一底座 core.win_env / core.fs_paths / i18n.detect_system_lang / store.resolve_effective_data_dir
11. app/api 旧单进程分叉收敛（测速取消不落盘、compare 路径规范化）
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import urllib.error
import urllib.request

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _make_junction(link: pathlib.Path, target: pathlib.Path) -> bool:
    if os.name != "nt":
        return False
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    return proc.returncode == 0 and link.exists()


def test_apply_settings_bool_string_false_not_flipped():
    """问题 1：store.apply_settings 必须复用 _as_bool，字符串 'false'/'0'/'no' 绝不翻成 True。"""
    from core import store

    store.apply_settings(
        {
            "cli_auto_approve_danger": True,
            "safety_risk_prompt": True,
            "compress_snapshots": True,
            "log_sanitize": True,
        }
    )
    res = store.apply_settings(
        {
            "cli_auto_approve_danger": "false",
            "safety_risk_prompt": "0",
            "compress_snapshots": "no",
            "log_sanitize": "off",
        }
    )
    assert res["cli_auto_approve_danger"] is False
    assert res["safety_risk_prompt"] is False
    assert res["compress_snapshots"] is False
    assert res["log_sanitize"] is False
    assert store.get_cli_auto_approve_danger() is False
    assert store.get_safety_risk_prompt() is False


def test_reparse_point_detection_and_wipe_safety(tmp_path):
    """问题 2：统一重解析点检测识别目录联接，快照列举忽略联接且 wipe_app_data 绝不误删目标内容。"""
    if os.name != "nt":
        pytest.skip("Windows junction only")

    from core import fs_paths, snapshots_store, store

    external_target = tmp_path / "precious_target"
    external_target.mkdir()
    precious_file = external_target / "do_not_delete.txt"
    precious_file.write_text("important", encoding="utf-8")

    # 1) 快照目录内放一个指向外部重要目录的目录联接 -> list_snapshot_folders 与 list_snapshots 均应跳过
    snap_root = tmp_path / "snaps"
    snap_root.mkdir()
    junc_in_snap = snap_root / "linked_folder"
    assert _make_junction(junc_in_snap, external_target)
    assert fs_paths.is_reparse_point(str(junc_in_snap)) is True
    assert "linked_folder" not in snapshots_store.list_snapshot_folders(str(snap_root))
    assert snapshots_store.list_snapshots(str(snap_root)) == []

    # 2) wipe_app_data 遇到数据目录内含目录联接 -> 只删联接本身，外部目标文件必须毫发无损
    data_dir = pathlib.Path(store.app_data_dir())
    data_dir.mkdir(parents=True, exist_ok=True)
    junc_in_data = data_dir / "linked_cache"
    assert _make_junction(junc_in_data, external_target)

    out = store.wipe_app_data(delete_data=True)
    assert out.get("ok") is True
    assert precious_file.exists(), "目录联接指向的外部目标文件被误删！"
    assert precious_file.read_text(encoding="utf-8") == "important"


def test_link_find_managed_flag_and_frontend_check(tmp_path):
    """问题 3：后端 linkfind.result 附带权威 managed 标记，前端 linkIsManaged 比对 r.link。"""
    from backend.service import create_backend_service
    from core import fs_migrate
    from core.link_find import LinkFind

    managed_link = str(tmp_path / "managed_link")
    unmanaged_link = str(tmp_path / "unmanaged_link")
    target = str(tmp_path / "target_dir")
    fs_migrate.save_links([{"link": managed_link, "target": target}])

    svc = create_backend_service(enable_trigger_engine=False)
    finder = LinkFind(target, mode="snapshot")
    finder._state = "done"
    finder._hits = [
        {"link": managed_link, "target": target, "kind": "junction", "source": "snapshot"},
        {"link": unmanaged_link, "target": target, "kind": "junction", "source": "snapshot"},
    ]
    svc._last_link_find = finder

    res = svc._act_link_find_result({})
    by_link = {item["link"]: item for item in res["hits"]}
    assert by_link[managed_link]["managed"] is True
    assert by_link[unmanaged_link]["managed"] is False

    node_bin = shutil.which("node")
    if node_bin:
        code = r"""
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const repo = process.env.WSMC_REPO_ROOT;
const sandbox = {
  console, Date, Math, Number, String, Boolean, Array, Object, Set, Map, Promise,
  document: { getElementById() { return null; }, querySelector() { return null; }, querySelectorAll() { return []; } },
  window: {},
  _linkMgr: { records: [{ link: "C:\\Games\\AppA", target: "D:\\AppA" }] },
  t: (k) => k,
};
const ctx = vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(path.join(repo, "web_shared", "js", "linkfind.js"), "utf8"), ctx);
if (!ctx.linkIsManaged("c:\\games\\appa\\")) throw new Error("linkIsManaged failed to match r.link");
if (ctx.linkIsManaged("C:\\Games\\Other")) throw new Error("linkIsManaged false positive");
console.log("LINKFIND_MANAGED_OK");
"""
        env = dict(os.environ, WSMC_REPO_ROOT=str(REPO_ROOT))
        proc = subprocess.run([node_bin, "-e", code], capture_output=True, text=True, encoding="utf-8", env=env)
        assert proc.returncode == 0, proc.stderr + proc.stdout
        assert "LINKFIND_MANAGED_OK" in proc.stdout


def test_link_find_uses_store_resolve_scan_params(monkeypatch, tmp_path):
    """问题 4：core/link_find.py 扫盘必须走 store.resolve_scan_params，显式传递 workers 与按盘参数。"""
    from core import link_find as lf_mod
    from core import store

    store.set_scan_workers(2)
    store.set_drive_perf("Z:", mft_procs=3, dir_threads=1, mft_read=2)
    resolved = store.resolve_scan_params("Z:\\")
    assert resolved["workers"] == 1
    assert resolved["mft_procs"] == 3
    assert resolved["mft_read"] == 2

    captured_kwargs: dict = {}

    def _fake_scan_to_snapshot(root, db_path, **kwargs):
        captured_kwargs.update(kwargs)
        raise RuntimeError("stop-after-capture")

    monkeypatch.setattr("core.scanner.scan_to_snapshot", _fake_scan_to_snapshot)
    finder = lf_mod.LinkFind(str(tmp_path / "target"), mode="scan", drives=["Z:\\"])
    finder._run()
    assert captured_kwargs.get("workers") == 1
    assert captured_kwargs.get("mft_procs") == 3
    assert captured_kwargs.get("mft_read") == 2


def test_danger_confirm_never_scans_unknown_folder_on_disk(tmp_path):
    """高危确认窗彻底移除现场扫目录：单文件可展示大小，未在快照中的目录绝不扫盘并给出清晰提示。"""
    from backend import danger_confirm as dc

    # 目录里有文件，但不传 known_sizes -> 绝不现场 scandir 枚举，应提示未在当前快照中
    folder = tmp_path / "big_unknown_dir"
    folder.mkdir()
    (folder / "a.bin").write_bytes(b"x" * 4096)

    req_zh = dc.build_danger_confirm_request(
        "compare.delete_path",
        {"root": str(tmp_path), "rel_path": "big_unknown_dir"},
        lang="zh",
    )
    assert "未在当前快照中" in req_zh.subtitle or "快照外" in req_zh.subtitle
    assert "4.00 KB" not in req_zh.subtitle
    assert not hasattr(dc, "_estimate_path_size_detail")

    # 单文件仍可直接用 os.path.getsize（O(1) 不扫目录）
    single = tmp_path / "one.bin"
    single.write_bytes(b"y" * 2048)
    req_file = dc.build_danger_confirm_request(
        "compare.delete_path",
        {"root": str(tmp_path), "rel_path": "one.bin"},
        lang="zh",
    )
    assert "2.00 KB" in req_file.subtitle

    # 命中 known_sizes -> 直接展示快照精确大小
    req_snap = dc.build_danger_confirm_request(
        "compare.delete_path",
        {"root": str(tmp_path), "rel_path": "big_unknown_dir"},
        lang="zh",
        known_sizes={str(folder): 5 * 1024 * 1024},
    )
    assert "5.00 MB" in req_snap.subtitle


def test_snapshots_list_pinned_display_size_and_cli_formatting(tmp_path):
    """问题 7：snapshots.list 返回权威 pinned 与 display_size，CLI 不再把 walk 快照显示为 0 B，且后端支持排序。"""
    from backend.service import create_backend_service
    from core import store
    from core.models import Entry, SnapshotMeta
    from core.snapshot import write_snapshot

    snap_dir = tmp_path / "snaps"
    snap_dir.mkdir()
    store.set_snapshot_dir(str(snap_dir))

    # 构造一份 walk 快照（actual_size_recorded=False, actual_size_total=0, total_size=2MB）
    walk_db = snap_dir / "walk.db"
    total = 2 * 1024 * 1024
    entries = [
        Entry(id=1, parent_id=None, name="", size=total, is_dir=True, mtime=1764500000, actual_size=None),
        Entry(id=2, parent_id=1, name="big.bin", size=total, is_dir=False, mtime=1764500000, actual_size=None),
        Entry(id=3, parent_id=1, name="small.bin", size=1024, is_dir=False, mtime=1764500000, actual_size=None),
    ]
    write_snapshot(
        str(walk_db),
        "C:\\WalkRoot",
        entries,
        SnapshotMeta(
            root="C:\\WalkRoot",
            scanned_at=1764500000.0,
            file_count=2,
            total_size=total,
            actual_size_recorded=False,
            actual_size_total=0,
        ),
    )
    store.set_pinned_snapshots([str(walk_db)])

    svc = create_backend_service(enable_trigger_engine=False)
    items = svc._act_list_snapshots({})
    assert len(items) == 1
    assert items[0]["pinned"] is True
    assert items[0]["display_size"] == total

    # 后端 compare.open 支持原生 sort 与 limit
    opened = svc._act_compare_open(
        {"old_path": str(walk_db), "new_path": str(walk_db), "sort": "size", "limit": 1}
    )
    assert len(opened["nodes"]) == 1
    assert opened["nodes"][0]["name"] == "big.bin"

    node_bin = shutil.which("node")
    if node_bin:
        code = r"""
import { formatHumanResult } from "./packages/cli/lib/format.js";
const snap = {
  root: "C:\\WalkRoot",
  scanned_at: 1764500000,
  total_size: 2097152,
  actual_size_recorded: false,
  actual_size_total: 0,
  display_size: 2097152,
  pinned: true,
  trigger_kind: "",
  note: "",
  path: "walk.db",
};
const listOut = formatHumanResult("snap.list", [snap]);
if (listOut.includes("0 B")) throw new Error("snap.list wrongly rendered 0 B:\n" + listOut);
if (!listOut.includes("2.00 MB")) throw new Error("snap.list missing 2.00 MB:\n" + listOut);
if (!listOut.includes("*")) throw new Error("snap.list missing pinned marker:\n" + listOut);
const scanOut = formatHumanResult("scan", { snapshot: snap, elapsed_s: 1.2 });
if (!scanOut.includes("2.00 MB")) throw new Error("scan summary missing 2.00 MB:\n" + scanOut);
console.log("CLI_FORMAT_OK");
"""
        proc = subprocess.run(
            [node_bin, "--input-type=module", "-e", code],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert proc.returncode == 0, proc.stderr + proc.stdout
        assert "CLI_FORMAT_OK" in proc.stdout


def test_logsync_tracks_all_non_ui_settings_and_winmsgs_reused():
    """问题 11 & 13：logsync 联动 settings_schema 不漏安全开关；links 接口复用 winmsgs 完整恢复文案。"""
    from core import logsync, winmsgs
    from backend.service import create_backend_service

    before = {
        "cli_auto_approve_danger": False,
        "safety_risk_prompt": True,
        "close_action": "ask",
        "size_source": "actual",
    }
    after = {
        "cli_auto_approve_danger": True,
        "safety_risk_prompt": False,
        "close_action": "tray",
        "size_source": "logical",
    }
    changes = logsync.diff_common_settings(before, after)
    changed_keys = {entry.split(":", 1)[0].strip() for entry in changes}
    assert changed_keys >= {
        "cli_auto_approve_danger",
        "safety_risk_prompt",
        "close_action",
        "size_source",
    }

    # winmsgs 复用核对
    assert winmsgs._link_registry_recovered_message()
    assert winmsgs._history_recovered_message()
    svc_src = (REPO_ROOT / "backend" / "service.py").read_text(encoding="utf-8")
    assert "_link_registry_recovered_message" in svc_src
    assert "_history_recovered_message" in svc_src


def test_frontend_settings_bounds_hover_min_and_path_case_insensitivity():
    """问题 9 & 18：hover_min 非法回退值统一为 10，Toast 上限严格对齐 20/60/30/120，主题回退 light，路径归一忽略大小写。"""
    from core.store_values import _normalize_ui_hover_group_min

    assert _normalize_ui_hover_group_min("invalid") == 10
    assert _normalize_ui_hover_group_min(None) == 10
    assert _normalize_ui_hover_group_min(-5) == 0

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not available")

    code = r"""
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const repo = process.env.WSMC_REPO_ROOT;

const sandbox = {
  console, Date, Math, Number, String, Boolean, Array, Object, Set, Map, Promise,
  setTimeout, clearTimeout,
  document: {
    documentElement: { setAttribute() {}, style: { setProperty() {} } },
    getElementById() { return null; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
  },
  window: { wsmcEvents: { on() { return () => {}; } } },
  navigator: { language: "zh-CN", hardwareConcurrency: 64 },
  localStorage: { getItem() { return null; }, setItem() {} },
};
const ctx = vm.createContext(sandbox);
for (const rel of ["web_shared/js/state.js", "web_shared/js/i18n.js", "web/js/util.js", "web/js/snapshots.js", "web/js/settings.js"]) {
  vm.runInContext(fs.readFileSync(path.join(repo, rel), "utf8"), ctx, { filename: rel });
}
if (ctx._normalizeHoverGroupMin("bad") !== 10) {
  throw new Error("frontend hover_group_min fallback should be 10, got " + ctx._normalizeHoverGroupMin("bad"));
}
if (ctx._normalizeUiTheme("weird") !== "light") {
  throw new Error("theme fallback should be light, got " + ctx._normalizeUiTheme("weird"));
}
if (ctx._normalizeUiTheme("auto") !== "auto") {
  throw new Error("theme valid auto should be preserved");
}
if (ctx._normalizeToastSeconds(99, 2, 20) !== 20) {
  throw new Error("toast info_base upper bound should clamp to 20");
}
if (ctx._normalizeToastSeconds(99, 20, 60) !== 60) {
  throw new Error("toast info_max upper bound should clamp to 60");
}
if (ctx._normalizeToastSeconds(99, 5, 30) !== 30) {
  throw new Error("toast warn_base upper bound should clamp to 30");
}
if (ctx._normPath("C:/Snaps/A.DB") !== ctx._normPath("c:\\snaps\\a.db")) {
  throw new Error("snapshots _normPath must be case-insensitive on Windows");
}
// 定时下次触发直接信任后端 next_trigger_at，不再本地推算
if (ctx._computeRuleNextTriggerMs({ enabled: true, kind: "time", next_trigger_at: 1800000000 }) !== 1800000000000) {
  throw new Error("_computeRuleNextTriggerMs should return backend next_trigger_at * 1000");
}
if (ctx._computeRuleNextTriggerMs({ enabled: true, kind: "time", mode: "daily", hour: 9, minute: 0 }) !== 0) {
  throw new Error("_computeRuleNextTriggerMs should return 0 without backend next_trigger_at");
}
console.log("FRONTEND_CONSISTENCY_OK");
"""
    env = dict(os.environ, WSMC_REPO_ROOT=str(REPO_ROOT))
    proc = subprocess.run([node_bin, "-e", code], capture_output=True, text=True, encoding="utf-8", env=env)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "FRONTEND_CONSISTENCY_OK" in proc.stdout


def test_unified_foundation_modules_and_app_api_parity(monkeypatch):
    """问题 5、8、12、14、15、16、17：统一公共底座模块存在且正常，app/api 测速取消不落盘。"""
    import threading
    from app.api import mftprocs
    from app.api.compare import _session_key
    from core import fs_paths, i18n, store, win_env

    assert isinstance(win_env.is_admin(default_non_win=False), bool)
    assert i18n.detect_system_lang() in ("zh", "en")
    assert fs_paths.same_path("C:/Foo/Bar/", "c:\\foo\\bar") is True
    assert fs_paths.is_under_path("C:\\Foo\\Bar\\a.txt", "c:/foo") is True
    assert fs_paths.is_under_path("C:\\FooBar\\a.txt", "c:/foo") is False
    assert store.resolve_effective_data_dir()

    # compare._session_key 规范化为绝对路径
    k1 = _session_key("./a.db", "./b.db")
    assert os.path.isabs(k1[0]) and os.path.isabs(k1[1])

    # migrate_fs 不再直接改写全局 ctypes.windll.kernel32
    mig_src = (REPO_ROOT / "core" / "migrate_fs.py").read_text(encoding="utf-8")
    assert "ctypes.windll.kernel32" not in mig_src

    # app/api/mftprocs.py 复用 core.perf_probe，且用户主动取消测速绝不落盘
    mft_api_src = (REPO_ROOT / "app" / "api" / "mftprocs.py").read_text(encoding="utf-8")
    assert "perf_probe" in mft_api_src

    saved_calls = []
    events = []

    class _FakeApi(mftprocs.MftProcsMixin):
        def _emit(self, ev, payload):
            events.append((ev, payload))

    api = _FakeApi()
    api._mft_test_cancel = threading.Event()
    api._mft_test_timed_out = False
    api._mft_test_partial = {}

    def _fake_measure_dir(root, cancel, on_progress=None):
        cancel.set()  # 模拟用户在跑出部分点后主动取消
        return {"points": [[1, 1.0], [2, 0.8]], "levels": [1, 2]}

    monkeypatch.setattr(mftprocs.dirprobe, "measure_dir_threads", _fake_measure_dir)
    monkeypatch.setattr(mftprocs.store, "save_perf_test", lambda *a, **k: saved_calls.append((a, k)))
    api._run_dir_thread_test("C:\\")
    assert saved_calls == [], "用户主动取消目录测速时不得落盘不完整结果"
    assert events and events[-1][0] == "mft-proc-test-cancelled"


def test_frontend_pending_exec_uses_delete_batch_and_case_insensitive_root():
    """问题 10 & 18：GUI 待删除批量执行优先走后端 delete.start_batch 长任务锁且根路径比较忽略大小写。"""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not available")

    code = r"""
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const repo = process.env.WSMC_REPO_ROOT;

const batchCalls = [];
const singleCalls = [];
const deletedMarked = [];
const sandbox = {
  console, Date, Math, Number, String, Boolean, Array, Object, Set, Map, Promise,
  setTimeout, clearTimeout,
  $: () => null,
  document: { getElementById() { return null; }, querySelector() { return null; }, querySelectorAll() { return []; } },
  window: {},
  t: (k) => k,
  fmtBytes: (n) => `${n} B`,
  toast: () => {},
  toastWarn: () => {},
  showConfirmDialog: async () => true,
  sortedPendingItems: (xs) => xs.slice(),
  pendingPathUnder: () => false,
    updatePendingBadge: () => {},
  updatePendingBadge: () => {},
  refreshPendingRow: () => {},
  renderPendingList: () => {},
  markSessionDeleted: (root, rel, perm) => deletedMarked.push({ root, rel, perm }),
  state: {
    compareRoot: "C:\\Root",
    api: {
      delete_path: async (...args) => { singleCalls.push(args); return { ok: true }; },
      delete_batch: async (root, items, permanent) => {
        batchCalls.push({ root, items, permanent });
        setTimeout(() => {
          ctx.onDeleteProgress({
            root,
            rel: "a.txt",
            done: 1,
            total: 2,
            deleted: 1,
            failed: 0,
            current: "a.txt",
            item_ok: true,
          });
          ctx.onDeleteBatchDone({
            ok: true,
            root,
            permanent,
            total: 2,
            deleted: 1,
            failed: 1,
            cancelled: false,
            deleted_rels: ["a.txt"],
            results: [
              { rel_path: "a.txt", ok: true },
              { rel_path: "b.txt", ok: false, code: "blacklist", error: "blocked" },
            ],
            errors: [{ rel_path: "b.txt", code: "blacklist", error: "blocked" }],
          });
        }, 5);
        return { started: true, task_id: "del-1" };
      },
    },
  },
  _pending: {
    executing: false,
    permanent: false,
    batch: null,
    lastResult: null,
    items: [
      { id: "p1", root: "c:/root/", rel: "a.txt", full: "c:\\root\\a.txt", size: 100, result: null },
      { id: "p2", root: "C:\\ROOT", rel: "b.txt", full: "C:\\ROOT\\b.txt", size: 200, result: null },
    ],
  },
};
const ctx = vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(path.join(repo, "web", "js", "util.js"), "utf8"), ctx);
vm.runInContext(fs.readFileSync(path.join(repo, "web_shared", "js", "pending_exec.js"), "utf8"), ctx);
// util.js 内定义了真实的 DOM showConfirmDialog，此处在加载后覆盖为测试桩
ctx.showConfirmDialog = async () => true;
ctx.toast = () => {};
ctx.toastWarn = () => {};
ctx.executePendingDeletes().then(() => {
  if (batchCalls.length !== 1) throw new Error("expected 1 delete_batch call, got " + batchCalls.length);
  if (singleCalls.length !== 0) throw new Error("should not fall back to delete_path");
  if (ctx._pending.items[0].result.status !== "ok") throw new Error("p1 should be ok");
  if (ctx._pending.items[1].result.status !== "blacklist") throw new Error("p2 should be blacklist");
  if (deletedMarked.length !== 1 || deletedMarked[0].rel !== "a.txt") throw new Error("markSessionDeleted mismatch");
  console.log("PENDING_BATCH_OK");
}).catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    env = dict(os.environ, WSMC_REPO_ROOT=str(REPO_ROOT))
    proc = subprocess.run([node_bin, "-e", code], capture_output=True, text=True, encoding="utf-8", env=env)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "PENDING_BATCH_OK" in proc.stdout


# =========================================================================
# Code Review 发现项回归覆盖（H1-H5 / M1-M7）
# =========================================================================


def _write_test_snapshot(
    db_path: pathlib.Path,
    *,
    root: str,
    files: list[tuple[str, int] | tuple[str, int, int]],
    scanned_at: float = 1764500000.0,
) -> pathlib.Path:
    from core.models import Entry, SnapshotMeta
    from core.snapshot import write_snapshot

    norm_files: list[tuple[str, int, int]] = []
    for item in files:
        if len(item) == 3:
            norm_files.append((str(item[0]), int(item[1]), int(item[2])))
        else:
            norm_files.append((str(item[0]), int(item[1]), int(scanned_at)))
    total = sum(sz for _, sz, _ in norm_files)
    entries: list[Entry] = [
        Entry(id=1, parent_id=None, name="", size=total, is_dir=True, mtime=int(scanned_at), actual_size=total)
    ]
    dir_ids: dict[str, int] = {"": 1}
    dir_sizes: dict[str, int] = {"": total}
    next_id = 2
    for rel, sz, _ in norm_files:
        parts = rel.replace("\\", "/").strip("/").split("/")
        cur = ""
        for seg in parts[:-1]:
            nxt = f"{cur}/{seg}" if cur else seg
            dir_sizes[nxt] = dir_sizes.get(nxt, 0) + sz
            cur = nxt
    for rel, sz, mt in norm_files:
        parts = rel.replace("\\", "/").strip("/").split("/")
        cur = ""
        parent_id = 1
        for seg in parts[:-1]:
            nxt = f"{cur}/{seg}" if cur else seg
            if nxt not in dir_ids:
                dir_ids[nxt] = next_id
                dsz = dir_sizes.get(nxt, 0)
                entries.append(
                    Entry(
                        id=next_id,
                        parent_id=parent_id,
                        name=seg,
                        size=dsz,
                        is_dir=True,
                        mtime=int(mt),
                        actual_size=dsz,
                    )
                )
                next_id += 1
            parent_id = dir_ids[nxt]
            cur = nxt
        entries.append(
            Entry(
                id=next_id,
                parent_id=parent_id,
                name=parts[-1],
                size=sz,
                is_dir=False,
                mtime=int(mt),
                actual_size=sz,
            )
        )
        next_id += 1
    meta = SnapshotMeta(
        root=root,
        scanned_at=scanned_at,
        file_count=len(norm_files),
        total_size=total,
        actual_size_total=total,
        actual_size_recorded=True,
    )
    write_snapshot(str(db_path), root, entries, meta)
    return db_path


def test_review_h1_activate_window_signatures_match(monkeypatch):
    """[H1] 窗口激活调用方与 core.win_env.activate_existing_app_window 参数签名必须一致。"""
    import inspect
    from app import singleinstance
    from backend import daemon
    from core import win_env

    sig = inspect.signature(win_env.activate_existing_app_window)
    assert "topmost_nudge" in sig.parameters

    seen_calls: list[dict[str, object]] = []

    def _fake_activate(*, topmost_nudge: bool = True) -> bool:
        seen_calls.append({"topmost_nudge": topmost_nudge})
        return True

    monkeypatch.setattr(win_env, "activate_existing_app_window", _fake_activate)
    assert singleinstance._activate_existing_window() is True
    assert daemon._activate_gui_window_only() is True
    assert seen_calls == [{"topmost_nudge": False}, {"topmost_nudge": True}]


def test_review_h2_h4_sse_events_and_pending_exec_resilience():
    """[H2/H4] SSE 事件表必须订阅 paths-deleted/task-failed/task-cancelled，且批量删除防串包防挂死。"""
    client_src = (REPO_ROOT / "web_shared" / "js" / "backend_client.js").read_text(encoding="utf-8")
    for ev in ("paths-deleted", "task-failed", "task-cancelled", "task-idle"):
        assert f'"{ev}"' in client_src, f"backend_client.js 漏订阅 SSE 事件 {ev}"

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not installed")

    code = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const repo = process.env.WSMC_REPO_ROOT;
let scenario = "stale";
let nextCallIdx = 0;

function makeSandbox() {
  const sandbox = {
    console,
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    document: { getElementById: () => null, querySelector: () => null, querySelectorAll: () => [] },
    window: {},
    $: () => null,
    t: (k, ...a) => `${k}:${a.join(",")}`,
    fmtBytes: (n) => `${n}B`,
    sortedPendingItems: (arr) => arr.slice(),
    pendingCountedIds: (arr) => new Set(arr.map((x) => x.id)),
    pendingPathUnder: () => false,
    updatePendingBadge: () => {},
    refreshPendingRow: () => {},
    renderPendingList: () => {},
    markSessionDeleted: () => {},
    state: {
      compareRoot: "C:\\RootA",
      api: {
        async get_backend_status() {
          return { ok: true, active_task: null };
        },
        async delete_batch(root, items, permanent) {
          nextCallIdx += 1;
          if (scenario === "stale") {
            // 先丢一条旧任务尾包和一条无关任务失败包，再正常结算当前任务
            setTimeout(() => {
              ctx.onDeleteProgress({ task_id: "del-old", root, rel: "a.txt", item_ok: false, item_code: "os" });
              ctx.onDeleteBatchDone({ task_id: "del-old", ok: false, aborted: true, results: [] });
              ctx.onDeleteBatchTaskEvent("task-failed", { task_id: "scan-old", error: "unrelated" });
              ctx.onDeleteBatchDone({
                task_id: "del-cur",
                ok: true,
                deleted_rels: ["a.txt"],
                results: [{ rel_path: "a.txt", ok: true }],
                errors: [],
              });
            }, 5);
            return { started: true, task_id: "del-cur" };
          }
          if (scenario === "early") {
            // 模拟 SSE delete-done 先于 HTTP startRes 抵达
            ctx.onDeleteBatchDone({
              task_id: "del-early",
              ok: true,
              deleted_rels: ["e.txt"],
              results: [{ rel_path: "e.txt", ok: true }],
              errors: [],
            });
            return { started: true, task_id: "del-early" };
          }
          if (scenario === "failed_multi") {
            setTimeout(() => {
              ctx.onDeleteBatchTaskEvent("task-failed", { task_id: "del-m1", error: "boom" });
            }, 5);
            return { started: true, task_id: "del-m1" };
          }
          return { started: false, error: "unexpected" };
        },
      },
    },
    _pending: { executing: false, permanent: false, batch: null, lastResult: null, items: [] },
  };
  const ctx = vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(path.join(repo, "web", "js", "util.js"), "utf8"), ctx);
  vm.runInContext(fs.readFileSync(path.join(repo, "web_shared", "js", "pending_exec.js"), "utf8"), ctx);
  ctx.showConfirmDialog = async () => true;
  ctx.toast = () => {};
  ctx.toastWarn = () => {};
  return ctx;
}

(async () => {
  // 场景 1：旧任务尾包与无关 task-failed 被忽略，当前任务成功
  scenario = "stale";
  let c1 = makeSandbox();
  c1._pending.items = [{ id: "1", root: "C:\\RootA", rel: "a.txt", size: 10, result: null }];
  await c1.executePendingDeletes();
  if (c1._pending.executing) throw new Error("s1 stuck executing");
  if (c1._pending.items[0].result.status !== "ok") throw new Error("s1 should be ok");

  // 场景 2：delete-done 早于 startRes 抵达仍可即时结算
  scenario = "early";
  let c2 = makeSandbox();
  c2._pending.items = [{ id: "2", root: "C:\\RootA", rel: "e.txt", size: 20, result: null }];
  await c2.executePendingDeletes();
  if (c2._pending.executing) throw new Error("s2 stuck executing");
  if (c2._pending.items[0].result.status !== "ok") throw new Error("s2 should be ok");

  // 场景 3：无活跃对比根时多分组执行，第 1 组触发 task-failed，必须解锁并把第 1/2 组都标失败
  scenario = "failed_multi";
  let c3 = makeSandbox();
  c3.state.compareRoot = "";
  c3._pending.items = [
    { id: "3a", root: "C:\\RootA", rel: "x.txt", size: 10, result: null },
    { id: "3b", root: "D:\\RootB", rel: "y.txt", size: 20, result: null },
  ];
  await c3.executePendingDeletes();
  if (c3._pending.executing) throw new Error("s3 stuck executing");
  if (!c3._pending.lastResult || c3._pending.lastResult.finished !== false) throw new Error("s3 should be aborted");
  if (c3._pending.items[0].result.status !== "fail") throw new Error("s3 group1 should fail");
  if (c3._pending.items[1].result.status !== "fail") throw new Error("s3 group2 should fail");
  if (c3._pending.lastResult.fail !== 2) throw new Error("s3 fail count should be 2");

  console.log("REVIEW_H2_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    env = dict(os.environ, WSMC_REPO_ROOT=str(REPO_ROOT))
    proc = subprocess.run([node_bin, "-e", code], capture_output=True, text=True, encoding="utf-8", env=env)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "REVIEW_H2_OK" in proc.stdout


def test_review_h3_m2_delete_rel_alias_and_batch_precheck(tmp_path, monkeypatch):
    """[H3/M2] 确认窗与查表必须兼容 rel/rel_path，且 delete.start_batch 预检与异常兜底完整。"""
    from backend import danger_confirm as dc
    from backend.service import create_backend_service
    from core import store

    scan_root = tmp_path / "root"
    (scan_root / "Docs").mkdir(parents=True)
    (scan_root / "Docs" / "big.bin").write_bytes(b"123")
    (scan_root / "Logs").mkdir(parents=True)
    (scan_root / "Logs" / "a.log").write_bytes(b"456")

    # 1) rel / rel_path / 纯字符串统一提取
    rels = dc.extract_delete_target_rels(
        "delete.start_batch",
        {"root": str(scan_root), "items": [{"rel": "Docs"}, {"rel_path": "Logs"}, "Cache"]},
    )
    assert rels == ["Docs", "Logs", "Cache"]
    assert dc.extract_delete_target_rels("compare.delete_path", {"root": str(scan_root), "rel": "Docs"}) == ["Docs"]

    req = dc.build_danger_confirm_request(
        "delete.start_batch",
        {"root": str(scan_root), "items": [{"rel": "Docs"}, {"rel_path": "Logs"}], "permanent": False},
        lang="zh",
    )
    assert req is not None
    joined_items = "\n".join(req.items)
    assert "2 项" in (req.subtitle + "\n" + joined_items)
    assert "Docs" in joined_items
    assert "Logs" in joined_items

    # 2) _lookup_danger_known_sizes 兼容 rel，且 delete.start_batch precheck 拦截空 root / 空 items / 跨根
    old_db = _write_test_snapshot(
        tmp_path / "old.db",
        root=str(scan_root),
        files=[("Docs/big.bin", 100, 100)],
        scanned_at=1000.0,
    )
    new_db = _write_test_snapshot(
        tmp_path / "new.db",
        root=str(scan_root),
        files=[("Docs/big.bin", 50 * 1024 * 1024, 200), ("Logs/a.log", 4096, 200)],
        scanned_at=2000.0,
    )

    svc = create_backend_service(enable_trigger_engine=False)
    try:
        opened = svc._act_compare_open({"old_path": str(old_db), "new_path": str(new_db), "_source": "gui"})
        assert "error" not in opened and opened.get("summary")

        known = svc._lookup_danger_known_sizes(
            "delete.start_batch",
            {"root": str(scan_root), "items": [{"rel": "Docs"}, {"rel_path": "Logs"}]},
        )
        assert any(v == 50 * 1024 * 1024 for v in known.values())
        assert any(v == 4096 for v in known.values())

        # precheck：空 root
        bad_root = svc._precheck_delete_batch({"root": "", "items": [{"rel": "Docs"}], "_source": "gui"})
        assert bad_root and bad_root.get("code") == "invalid_root"
        # precheck：空 items
        bad_items = svc._precheck_delete_batch({"root": str(scan_root), "items": [], "_source": "gui"})
        assert bad_items and bad_items.get("code") == "INVALID_ARGS"
        # precheck：GUI 跨对比根
        mismatch = svc._precheck_delete_batch(
            {"root": str(tmp_path / "other_root"), "items": [{"rel": "Docs"}], "_source": "gui"}
        )
        assert mismatch and mismatch.get("code") == "root_mismatch"
        # precheck：合法通过
        assert svc._precheck_delete_batch({"root": str(scan_root), "items": [{"rel": "Docs"}], "_source": "gui"}) is None

        # 3) _task_delete_batch 遇未预期异常时仍必须发带 task_id 的 delete-done(ok=False, aborted=True)
        emitted: list[tuple[str, dict]] = []

        class _DummyCtx:
            task_id = "del-crash-1"

            def is_cancelled(self) -> bool:
                return False

            def update_progress(self, _p: dict) -> None:
                pass

            def emit(self, ev: str, data: dict) -> None:
                emitted.append((ev, data))

        monkeypatch.setattr(store, "storage_status", lambda: {"ok": True})
        monkeypatch.setattr(store, "get_delete_blacklist", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
        res = svc._task_delete_batch(
            _DummyCtx(),
            {"root": str(scan_root), "items": [{"rel": "Docs"}], "permanent": False},
        )
        assert res.get("ok") is False and res.get("aborted") is True
        done_events = [d for ev, d in emitted if ev == "delete-done"]
        assert len(done_events) == 1
        assert done_events[0]["task_id"] == "del-crash-1"
        assert done_events[0]["aborted"] is True
    finally:
        svc._close_diff_locked()


def test_review_h5_compare_sort_delta_abs_and_mtime(tmp_path):
    """[H5] compare.open/children 排序 delta 必须按绝对值降序，mtime 必须按 mtime 降序。"""
    from backend.service import create_backend_service

    root = str(tmp_path / "disk")
    old_db = _write_test_snapshot(
        tmp_path / "old.db",
        root=root,
        files=[("big_shrink.bin", 10000, 100), ("small_grow.bin", 100, 100)],
        scanned_at=1000.0,
    )
    new_db = _write_test_snapshot(
        tmp_path / "new.db",
        root=root,
        files=[
            ("big_shrink.bin", 1000, 100),  # delta = -9000, mtime = 100
            ("small_grow.bin", 600, 500),  # delta = +500,  mtime = 500
            ("mid_grow.bin", 2000, 300),  # delta = +2000, mtime = 300
        ],
        scanned_at=2000.0,
    )

    svc = create_backend_service(enable_trigger_engine=False)
    try:
        res_delta = svc._act_compare_open(
            {"old_path": str(old_db), "new_path": str(new_db), "sort": "delta", "_source": "cli"}
        )
        assert "error" not in res_delta
        names_delta = [n["name"] for n in res_delta["nodes"]]
        assert names_delta == ["big_shrink.bin", "mid_grow.bin", "small_grow.bin"]

        res_mtime = svc._act_compare_children({"rel_path": "", "sort": "mtime", "_source": "cli"})
        assert "error" not in res_mtime
        names_mtime = [n["name"] for n in res_mtime["nodes"]]
        assert names_mtime == ["small_grow.bin", "mid_grow.bin", "big_shrink.bin"]
    finally:
        svc._close_diff_locked()


def test_review_m1_imported_snapshot_preserves_case_and_selection():
    """[M1] 导入快照必须保留原始大小写传给后端，且大小写差异下仍保持选中态。"""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not installed")

    code = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const repo = process.env.WSMC_REPO_ROOT;
let capturedReadPaths = null;

function makeLeaf() {
  return {
    onclick: null,
    title: "",
    textContent: "",
    className: "",
    dataset: {},
    classList: { add: () => {}, remove: () => {}, contains: () => false, toggle: () => {} },
    setAttribute: () => {},
    getAttribute: () => "",
    addEventListener: () => {},
  };
}

function makeEl(tag) {
  const classes = new Set();
  const attrs = {};
  const el = {
    tagName: String(tag || "div").toUpperCase(),
    className: "",
    textContent: "",
    innerHTML: "",
    dataset: {},
    children: [],
    classList: {
      add: (...cs) => cs.forEach((c) => classes.add(c)),
      remove: (...cs) => cs.forEach((c) => classes.delete(c)),
      contains: (c) => classes.has(c),
      toggle: (c, f) => (f ? classes.add(c) : classes.delete(c)),
    },
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => attrs[k],
    appendChild: (ch) => { el.children.push(ch); return ch; },
    addEventListener: () => {},
    querySelector: () => makeLeaf(),
    querySelectorAll: () => [],
  };
  return el;
}

const origPath = "C:\\CustomDir\\SnapA.db";
const sandbox = {
  console,
  document: {
    createElement: makeEl,
    getElementById: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
  },
  window: {},
  $: () => null,
  t: (k) => k,
  fmtBytes: (n) => `${n}B`,
  fmtTime: () => "2026-01-01",
  fmtShortTime: () => "01-01",
  escapeHtml: (s) => String(s || ""),
  syncEmptyGuideVisibility: () => {},
  syncCompareBtn: () => {},
  updatePickers: () => {},
  renderSnapshotList: () => {},
  toast: () => {},
  toastWarn: () => {},
  state: {
    snapshots: [],
    folders: [],
    folderCollapsed: {},
    importedPaths: { "c:\\customdir\\snapa.db": origPath },
    pinnedPaths: new Set(),
    oldPath: "c:\\customdir\\snapa.db",
    newPath: "",
    api: {
      async list_snapshots() {
        return { snapshots: [], folders: [] };
      },
      async read_snapshot_infos(paths) {
        capturedReadPaths = paths.slice();
        return { items: [{
          path: paths[0],
          root: "C:\\",
          scanned_at: 1700000000,
          total_size: 1024,
          display_size: 1024,
          file_count: 10,
          compressed: false,
          note: "",
          folder: "",
        }] };
      },
    },
  },
};

const ctx = vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(path.join(repo, "web", "js", "util.js"), "utf8"), ctx);
vm.runInContext(fs.readFileSync(path.join(repo, "web", "js", "pick.js"), "utf8"), ctx);
vm.runInContext(fs.readFileSync(path.join(repo, "web", "js", "snapshots.js"), "utf8"), ctx);
ctx.renderSnapshotList = () => {};
ctx.updatePickers = () => {};

ctx.loadSnapshots({ quiet: true }).then(() => {
  if (!capturedReadPaths || capturedReadPaths[0] !== origPath) {
    throw new Error("expected original case path, got: " + JSON.stringify(capturedReadPaths));
  }
  const found = ctx.snapByPath("c:\\customdir\\snapa.db");
  if (!found || found.path !== origPath) {
    throw new Error("snapByPath failed case-insensitive lookup");
  }
  const { el } = ctx.buildSnapEl(found);
  if (!String(el.className || "").includes("sel-old")) {
    throw new Error("buildSnapEl lost sel-old state: " + el.className);
  }
  console.log("REVIEW_M1_OK");
}).catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    env = dict(os.environ, WSMC_REPO_ROOT=str(REPO_ROOT))
    proc = subprocess.run([node_bin, "-e", code], capture_output=True, text=True, encoding="utf-8", env=env)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "REVIEW_M1_OK" in proc.stdout


def test_review_m4_m5_m7_store_rollback_free_bytes_and_dangling_junction(tmp_path):
    """[M4/M5/M7] apply_settings 异常回滚内存态、query_free_bytes 展开回溯、悬空目录联接安全删除。"""
    from core import fs_delete, fs_paths, store

    # M4：apply_settings 校验异常必须回滚前面已修改的内存项
    orig_compress = store.get_compress_snapshots()
    with pytest.raises((ValueError, TypeError)):
        store.apply_settings({"compress_snapshots": not orig_compress, "mft_procs": "not_an_int"})
    assert store.get_compress_snapshots() == orig_compress

    # M5：支持 ~ 展开与不存在深层子路径向上回溯
    home_free = fs_paths.query_free_bytes("~")
    assert home_free is not None and home_free > 0
    deep_free = fs_paths.query_free_bytes(str(tmp_path / "no_such_a" / "no_such_b"))
    assert deep_free is not None and deep_free > 0

    # M7：Windows 悬空目录联接（目标已删）必须被 is_reparse_dir 识别并被 delete_guarded 干净移除
    if os.name == "nt":
        target = tmp_path / "junc_target"
        link = tmp_path / "dangling_junc"
        target.mkdir()
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            pytest.skip(f"mklink /J unavailable: {proc.stderr or proc.stdout}")
        target.rmdir()  # 制造悬空联接
        assert not os.path.isdir(str(link))
        assert fs_paths.is_reparse_dir(str(link)) is True
        fs_delete.delete_guarded(
            str(link),
            permanent=True,
            channel=fs_delete.CHANNEL_PROGRAM,
            blacklist=[],
        )
        assert not os.path.lexists(str(link))

