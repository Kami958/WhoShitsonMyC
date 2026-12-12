"""短命独立扫描工作进程隔离器：单次扫描在独立子进程中跑无锁多线程，扫完退出即 100% 归还内存。

主常驻后端进程不直接加载百万级 MFT 建树对象，平时保持极低常驻内存；发起扫描时拉起 1 个短命
扫描进程（源码态走 ``python -m backend.scan_worker``，打包态走 ``exe --scan-worker``），通过
标准输入/输出 JSON 行实时同步进度与取消，并在 Windows 上绑定 ``KILL_ON_JOB_CLOSE`` 作业对象
防孤儿残留。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

from core import applog, i18n, store
from core.compress import CompressCancelled
from core.models import parse_schedule_run_id
from core.scanner import ScanCancelled, scan_to_snapshot
from core.snapshots_store import (
    SnapshotInfo,
    discard_snapshot_staging,
    publish_snapshot_staging,
    reserve_snapshot_staging,
)


def _create_single_child_job(pid: int) -> int | None:
    """将单个短命扫描子进程绑定到 KILL_ON_JOB_CLOSE 作业对象，防止父进程强退遗留孤儿进程。"""
    if os.name != "nt" or not pid:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.CreateJobObjectW.restype = ctypes.c_void_p
        k32.SetInformationJobObject.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        k32.SetInformationJobObject.restype = wintypes.BOOL
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = wintypes.BOOL

        job = k32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE (0x2000) | JOB_OBJECT_LIMIT_BREAKAWAY_OK (0x0800)
        info.BasicLimitInformation.LimitFlags = 0x2000 | 0x0800
        if not k32.SetInformationJobObject(
            ctypes.c_void_p(job), 9, ctypes.byref(info), ctypes.sizeof(info)
        ):
            k32.CloseHandle(ctypes.c_void_p(job))
            return None
        hp = k32.OpenProcess(0x0101, False, int(pid))
        if not hp:
            k32.CloseHandle(ctypes.c_void_p(job))
            return None
        try:
            if not k32.AssignProcessToJobObject(ctypes.c_void_p(job), ctypes.c_void_p(hp)):
                k32.CloseHandle(ctypes.c_void_p(job))
                return None
        finally:
            k32.CloseHandle(ctypes.c_void_p(hp))
        return int(job)
    except Exception:  # noqa: BLE001
        return None


def _close_job_handle(job: int | None) -> None:
    if os.name != "nt" or not job:
        return
    try:
        import ctypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle(ctypes.c_void_p(job))
    except Exception:  # noqa: BLE001
        pass


def _worker_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--scan-worker"]
    return [sys.executable, "-m", "backend.scan_worker"]


def _run_scan_subprocess(
    cmd: list[str],
    req: dict[str, Any],
    *,
    env: dict[str, str],
    creationflags: int,
    cancel_event: threading.Event | None,
    on_progress: Callable[[dict[str, Any]], None] | None,
) -> tuple[dict[str, Any] | None, int | None, str, bool]:
    """拉起一次短命扫描子进程并收集协议输出。

    返回 ``(final_result, rc, stderr_txt, had_protocol_output)``；
    若启动前或通信期抛异常，``rc`` 为 ``None`` 且 ``stderr_txt`` 带错误文本。
    """
    if cancel_event is not None and cancel_event.is_set():
        return {"event": "cancelled"}, 0, "", True
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=creationflags,
        )
    except Exception as exc:  # noqa: BLE001
        return None, None, str(exc), False
    job = _create_single_child_job(proc.pid)
    job_lock = threading.Lock()
    job_box: list[int | None] = [job]

    def _close_job_once() -> None:
        with job_lock:
            h = job_box[0]
            job_box[0] = None
        if h:
            _close_job_handle(h)

    stop_watch = threading.Event()

    def _watch_cancel() -> None:
        if cancel_event is None:
            return
        while not stop_watch.is_set():
            if cancel_event.wait(0.1):
                try:
                    if proc.stdin and not proc.stdin.closed:
                        proc.stdin.write(json.dumps({"cmd": "cancel"}) + "\n")
                        proc.stdin.flush()
                except OSError:
                    pass
                # 给工作进程留出优雅清理暂存文件的时间，超时先 terminate 再 kill/关 Job 彻底断绝僵尸进程
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    try:
                        proc.terminate()
                        proc.wait(timeout=1.5)
                    except (OSError, subprocess.TimeoutExpired):
                        try:
                            proc.kill()
                        except OSError:
                            pass
                        _close_job_once()
                return

    watcher = threading.Thread(
        target=_watch_cancel, daemon=True, name="wsmc-scan-cancel-watch"
    )
    watcher.start()

    # 并发排空 stderr，避免子进程写出超过 Windows 4 KB 管道缓冲的警告日志时双向死锁
    stderr_chunks: list[str] = []
    stderr_len = [0]
    _STDERR_CAP = 64 * 1024

    def _drain_stderr() -> None:
        if proc.stderr is None:
            return
        try:
            while True:
                chunk = proc.stderr.read(4096)
                if not chunk:
                    break
                if stderr_len[0] < _STDERR_CAP:
                    keep = chunk[: _STDERR_CAP - stderr_len[0]]
                    stderr_chunks.append(keep)
                    stderr_len[0] += len(keep)
        except Exception:  # noqa: BLE001
            pass

    stderr_drainer = threading.Thread(
        target=_drain_stderr, daemon=True, name="wsmc-scan-stderr-drain"
    )
    stderr_drainer.start()

    final_result: dict[str, Any] | None = None
    had_protocol_output = False
    try:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(req, ensure_ascii=True) + "\n")
        proc.stdin.flush()

        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            ev = msg.get("event")
            if ev == "log":
                had_protocol_output = True
                applog.ingest_external(
                    str(msg.get("level") or "INFO"),
                    str(msg.get("message") or ""),
                    traceback_text=str(msg.get("traceback") or ""),
                    ts=msg.get("ts"),
                )
            elif ev == "progress":
                had_protocol_output = True
                if on_progress is not None:
                    prog_payload: dict[str, Any] = {
                        "files": int(msg.get("files") or 0),
                        "current": str(msg.get("current") or ""),
                        "scan_mode": str(msg.get("scan_mode") or ""),
                        "root": str(msg.get("root") or req["root"]),
                    }
                    if msg.get("stage"):
                        prog_payload["stage"] = str(msg.get("stage"))
                    on_progress(prog_payload)
            elif ev in ("done", "cancelled", "error"):
                had_protocol_output = True
                final_result = msg
                break
        rc = proc.wait(timeout=15.0)
        stderr_drainer.join(timeout=2.0)
        stderr_txt = "".join(stderr_chunks).strip()
        return final_result, rc, stderr_txt, had_protocol_output
    except Exception as exc:  # noqa: BLE001
        try:
            proc.terminate()
            proc.wait(timeout=3.0)
        except Exception:  # noqa: BLE001
            pass
        rc_after = proc.poll()
        stderr_drainer.join(timeout=1.0)
        stderr_txt = "".join(stderr_chunks).strip() or str(exc)
        return None, rc_after, stderr_txt, had_protocol_output
    finally:
        stop_watch.set()
        watcher.join(timeout=1.0)
        stderr_drainer.join(timeout=1.0)
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except (OSError, ValueError):
                    pass
        _close_job_once()


def run_isolated_scan(
    *,
    root: str,
    out_dir: str = "",
    follow_symlinks: bool = False,
    no_mft: bool = False,
    compress: bool | None = None,
    workers: int = 0,
    mft_procs: int = 0,
    mft_read: int = 0,
    lang: str | None = None,
    trigger_kind: str = "",
    schedule_run_id: int | None = None,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """在单个短命子进程中完成一次完整扫描并落盘，返回终态结果字典。"""
    norm_run_id = parse_schedule_run_id(schedule_run_id)
    req = {
        "root": os.path.abspath(str(root)),
        "out_dir": os.path.abspath(str(out_dir)) if out_dir else "",
        "follow_symlinks": bool(follow_symlinks),
        "no_mft": bool(no_mft),
        "compress": compress,
        "workers": int(workers or 0),
        "mft_procs": int(mft_procs or 0),
        "mft_read": int(mft_read or 0),
        "lang": str(lang or i18n.get_lang()),
        "trigger_kind": str(trigger_kind or "").strip(),
        "schedule_run_id": norm_run_id,
        "log_level": applog.get_min_level(),
        "log_sanitize": applog.get_sanitize_enabled(),
    }
    cmd = _worker_command()
    creationflags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
    from .daemon import clean_pyinstaller_env

    # 打包单文件态下若当前父进程的展开目录完整可读，直接复用避免每次扫盘重解压几十 MB；
    # 展开目录缺失或损坏时再退回清理环境重新展开。
    is_frozen = bool(getattr(sys, "frozen", False))
    reuse_pack_env = False
    if is_frozen:
        try:
            from core import packenv

            reuse_pack_env = bool(packenv.check_pack_env(retry=False)[0])
        except Exception:  # noqa: BLE001
            reuse_pack_env = False

    if reuse_pack_env:
        env = dict(os.environ)
        env.pop("PYINSTALLER_RESET_ENVIRONMENT", None)
    else:
        env = clean_pyinstaller_env()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"

    final_result, rc, stderr_txt, had_protocol_output = _run_scan_subprocess(
        cmd,
        req,
        env=env,
        creationflags=creationflags,
        cancel_event=cancel_event,
        on_progress=on_progress,
    )

    # 复用单文件展开目录时，若目录内除标准库外的动态库被安全软件误删/锁定导致子进程
    # 未输出任何协议行即异常退出，自动清空环境重新解压并重试一次。
    if (
        reuse_pack_env
        and final_result is None
        and not had_protocol_output
        and not (cancel_event is not None and cancel_event.is_set())
    ):
        applog.warn(
            "scan worker failed before handshake while reusing packed env; retrying with fresh unpack"
            f" | rc={rc}"
        )
        fresh_env = clean_pyinstaller_env()
        fresh_env["PYTHONIOENCODING"] = "utf-8"
        fresh_env["PYTHONUTF8"] = "1"
        final_result, rc, stderr_txt, _had_proto_retry = _run_scan_subprocess(
            cmd,
            req,
            env=fresh_env,
            creationflags=creationflags,
            cancel_event=cancel_event,
            on_progress=on_progress,
        )

    if final_result is not None:
        if final_result.get("event") == "done":
            return {
                "ok": True,
                "snapshot": final_result.get("snapshot") or {},
                "elapsed_s": float(final_result.get("elapsed_s") or 0.0),
                "warning": final_result.get("warning") or "",
                "timings": final_result.get("timings") or {},
            }
        if final_result.get("event") == "cancelled":
            return {"ok": False, "cancelled": True}
        return {"ok": False, "error": str(final_result.get("message") or "scan failed")}

    if cancel_event is not None and cancel_event.is_set():
        return {"ok": False, "cancelled": True}
    return {
        "ok": False,
        "error": stderr_txt or f"scan worker exited unexpectedly (code={rc})",
    }


def _configure_utf8_stdio() -> None:
    """将工作进程 stdio 统一设为 UTF-8，防止非 UTF-8 系统代码页下写入中文乱码。"""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass


_STDOUT_LOCK = threading.Lock()


_SYSTEM_BUILD_TEXTS_LOW = frozenset(
    {
        "正在汇总目录",
        "aggregating folders",
    }
)
_SYSTEM_SAVE_TEXTS_LOW = frozenset(
    {
        "正在建立索引",
        "building index",
        "正在保存快照",
        "saving snapshot",
        "正在压缩快照",
        "compressing snapshot",
    }
)


def _detect_scan_mode(cur_str: str) -> str:
    """根据进度文案前缀识别当前扫描模式（仅识别 MFT 系统前缀，其余一律视作 walk）。"""
    s = str(cur_str or "")
    if s.startswith("MFT：") or s.startswith("MFT:"):
        return "mft"
    return "walk"


def _detect_scan_stage(cur_str: str, mode: str | None = None) -> str:
    """严格判定扫描阶段（read / build / save），严禁对普通磁盘目录路径做裸子串撞词匹配。"""
    s = str(cur_str or "").strip()
    if not s:
        return "read"
    actual_mode = mode if mode in ("mft", "walk") else _detect_scan_mode(s)
    low = s.lower()

    if actual_mode == "mft":
        if s.startswith("MFT："):
            body = s[4:].strip()
        elif low.startswith("mft:"):
            body = s[4:].strip()
        else:
            body = ""
        body_low = body.lower()
        if body in ("建立索引", "完成") or body_low in ("building index", "done"):
            return "save"
        if (
            body == "构建目录树"
            or body.startswith("构建并写入")
            or body_low == "building tree"
            or body_low.startswith("building & writing")
        ):
            return "build"
        return "read"

    # walk 模式仅认可后端明确发出的精确系统状态文案，普通路径一律判为 read
    if low in _SYSTEM_SAVE_TEXTS_LOW:
        return "save"
    if low in _SYSTEM_BUILD_TEXTS_LOW:
        return "build"
    return "read"


def _emit_line(obj: dict[str, Any]) -> None:
    line = json.dumps(obj, ensure_ascii=True) + "\n"
    with _STDOUT_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()


def worker_main() -> int:
    """短命扫描工作进程入口：读一条 JSON 任务配置，流式输出进度 JSON 行并退出。"""
    _configure_utf8_stdio()
    first_line = sys.stdin.readline()
    if not first_line:
        return 2
    try:
        cfg = json.loads(first_line)
    except ValueError as exc:
        _emit_line({"event": "error", "message": f"invalid request: {exc}"})
        return 2

    # 同步主进程日志设置并将子进程日志实时回传给主后端内存缓冲
    applog.set_stderr_mirror_suppressed(True)
    if cfg.get("log_sanitize") is not None:
        applog.set_sanitize_enabled(bool(cfg.get("log_sanitize")))
    if cfg.get("log_level"):
        applog.set_min_level(str(cfg.get("log_level")))

    def _forward_log(entry: dict[str, Any]) -> None:
        _emit_line(
            {
                "event": "log",
                "level": entry.get("level") or "INFO",
                "message": entry.get("message") or "",
                "traceback": entry.get("traceback") or "",
                "ts": entry.get("ts"),
            }
        )

    applog.add_listener(_forward_log)

    cancel_evt = threading.Event()

    def _listen_cancel() -> None:
        try:
            for line in sys.stdin:
                if "cancel" in line:
                    cancel_evt.set()
                    return
        except Exception:  # noqa: BLE001
            pass

    threading.Thread(target=_listen_cancel, daemon=True, name="wsmc-worker-stdin").start()

    req_lang = str(cfg.get("lang") or "zh")
    i18n.set_lang(req_lang)
    root = str(cfg.get("root") or "")
    out_dir = str(cfg.get("out_dir") or "")
    follow_symlinks = bool(cfg.get("follow_symlinks", False))
    no_mft = bool(cfg.get("no_mft", False))
    workers = int(cfg.get("workers") or 0)
    mft_procs = int(cfg.get("mft_procs") or 0)
    mft_read = int(cfg.get("mft_read") or 0)
    trigger_kind = str(cfg.get("trigger_kind") or "").strip()
    schedule_run_id = parse_schedule_run_id(cfg.get("schedule_run_id"))

    if not out_dir or cfg.get("compress") is None or workers <= 0:
        if not out_dir:
            store.initialize_storage()
        else:
            try:
                store.initialize_storage()
            except Exception:  # noqa: BLE001
                pass
        do_compress = (
            store.get_compress_snapshots()
            if cfg.get("compress") is None
            else bool(cfg.get("compress"))
        )
        scan_params = store.resolve_scan_params(
            root if not out_dir else "",
            workers=workers if workers > 0 else None,
            mft_procs=mft_procs if mft_procs > 0 else None,
            mft_read=mft_read if mft_read > 0 else None,
        )
        workers = int(scan_params["workers"] or os.cpu_count() or 2)
        mft_procs = int(scan_params["mft_procs"] or 0)
        mft_read = int(scan_params["mft_read"] or 0)
    else:
        do_compress = bool(cfg.get("compress"))

    applog.info(
        "scan started"
        f" | root={root} | no_mft={no_mft} | compress={do_compress}"
        f" | workers={workers} | mft_procs={mft_procs} | mft_read={mft_read}"
        f" | trigger={trigger_kind or 'manual'}"
    )

    t0 = time.perf_counter()
    staging_path = ""
    last_emit = [0.0]
    last_mode = [""]
    last_stage = [""]

    def _on_progress(files: int, current: str) -> None:
        now = time.perf_counter()
        cur_str = str(current or "")
        mode = _detect_scan_mode(cur_str)
        stage = _detect_scan_stage(cur_str, mode=mode)
        mode_changed = mode != last_mode[0]
        stage_changed = stage != last_stage[0]
        if not mode_changed and not stage_changed and (now - last_emit[0] < 0.2):
            return
        last_emit[0] = now
        last_mode[0] = mode
        last_stage[0] = stage
        _emit_line(
            {
                "event": "progress",
                "files": int(files),
                "current": cur_str,
                "scan_mode": mode,
                "stage": stage,
                "root": root,
            }
        )

    try:
        staging_path, final_db_path = reserve_snapshot_staging(
            root, out_dir=out_dir or None
        )
        meta = scan_to_snapshot(
            root,
            staging_path,
            follow_symlinks=follow_symlinks,
            progress=_on_progress,
            cancel=cancel_evt.is_set,
            workers=workers,
            no_mft=no_mft,
            mft_procs=mft_procs or None,
            mft_read=mft_read or None,
            trigger_kind=trigger_kind,
            schedule_run_id=schedule_run_id,
        )
        actual_mode = str(meta.scan_mode or last_mode[0] or "walk")
        raw_db_bytes = 0
        try:
            raw_db_bytes = os.path.getsize(staging_path)
        except OSError:
            pass
        t_comp0 = time.perf_counter()
        if not do_compress:
            _emit_line(
                {
                    "event": "progress",
                    "files": meta.file_count,
                    "current": i18n.t("正在保存快照", "Saving snapshot"),
                    "scan_mode": actual_mode,
                    "stage": "save",
                    "root": meta.root,
                }
            )
        final_path, is_compressed, compress_warn = publish_snapshot_staging(
            staging_path,
            final_db_path,
            meta,
            compress=do_compress,
            cancel=cancel_evt.is_set,
            on_compress_start=lambda: _emit_line(
                {
                    "event": "progress",
                    "files": meta.file_count,
                    "current": i18n.t("正在压缩快照", "Compressing snapshot"),
                    "scan_mode": actual_mode,
                    "stage": "save",
                    "root": meta.root,
                }
            ),
        )
        compress_s = max(0.0, time.perf_counter() - t_comp0) if is_compressed else 0.0
        final_bytes = 0
        try:
            final_bytes = os.path.getsize(final_path)
        except OSError:
            pass
        elapsed_s = round(max(0.0, time.perf_counter() - t0), 2)
        timings = {
            "mode": actual_mode,
            "mft_read_s": round(float(meta.mft_read_s or 0.0), 2),
            "mft_parse_s": round(float(meta.mft_parse_s or 0.0), 2),
            "db_write_s": round(float(meta.db_write_s or 0.0), 2),
            "walk_s": round(float(meta.walk_s or 0.0), 2),
            "compress_s": round(compress_s, 2),
            "compressed": bool(is_compressed),
            "total_s": elapsed_s,
        }
        applog.info(
            "scan done"
            f" | mode={actual_mode} | files={meta.file_count} | dirs={meta.dir_count}"
            f" | read_s={timings['mft_read_s']:.2f} | parse_s={timings['mft_parse_s']:.2f}"
            f" | db_write_s={timings['db_write_s']:.2f} | walk_s={timings['walk_s']:.2f}"
            f" | compress_s={timings['compress_s']:.2f} | total_s={elapsed_s:.2f}"
            f" | raw_mb={raw_db_bytes / (1024 * 1024):.1f} | final_mb={final_bytes / (1024 * 1024):.1f}"
        )
        info = SnapshotInfo(
            path=final_path,
            root=meta.root,
            scanned_at=meta.scanned_at,
            total_size=meta.total_size,
            file_count=meta.file_count,
            skipped_count=len(meta.skipped),
            compressed=is_compressed,
            format_version=meta.format_version,
            actual_size_total=meta.actual_size_total,
            actual_size_recorded=bool(meta.actual_size_recorded),
            actual_size_unrecorded=int(meta.actual_size_unrecorded or 0),
            trigger_kind=(meta.trigger_kind or "").strip(),
            schedule_run_id=parse_schedule_run_id(meta.schedule_run_id),
        )
        _emit_line(
            {
                "event": "done",
                "snapshot": info.to_dict(),
                "elapsed_s": elapsed_s,
                "warning": compress_warn or "",
                "timings": timings,
            }
        )
        return 0
    except (ScanCancelled, CompressCancelled):
        discard_snapshot_staging(staging_path)
        applog.info(f"scan cancelled | root={root}")
        _emit_line({"event": "cancelled"})
        return 0
    except store.SnapshotDirUnavailable as exc:
        discard_snapshot_staging(staging_path)
        from core import winmsgs

        applog.warn(f"scan failed: snapshot dir unavailable | reason={exc.reason}")
        _emit_line({"event": "error", "message": winmsgs._snapshot_dir_error_message(exc.reason)})
        return 1
    except Exception as exc:  # noqa: BLE001
        discard_snapshot_staging(staging_path)
        applog.exception("scan worker failed", exc)
        _emit_line({"event": "error", "message": str(exc)})
        return 1
    finally:
        applog.remove_listener(_forward_log)


if __name__ == "__main__":
    raise SystemExit(worker_main())
