"""本机磁盘性能探测与按盘参数汇总（无 UI 依赖）。

供桌面界面与命令行模式共用：
- 目录遍历线程数实测（``measure_dir_threads``）
- NTFS 主文件表读速与解析进程数实测（``measure_mft_read_speed`` / ``measure_mft_parse``）
- 串联两段并按需落盘的统一入口（``run_perf_probe``）
- 固定磁盘及当前生效性能参数汇总（``list_perf_drives``）
"""

from __future__ import annotations

import gc
import math
import mmap
import os
import threading
import time
from collections.abc import Callable

from . import applog, i18n, memprobe, store
from .mft.pipeline import read_and_parse_mft
from .mft.procs import _MAX_PROCS
from .mft.scan import _drive_letter_and_root, can_read_mft_volume
from .mft.volume import (
    close_handle,
    fill_mft_buffer,
    open_volume,
    parse_boot,
    read_at,
    resolve_mft_layout,
)
from .scanner import ScanCancelled, scan_to_snapshot

# 目录遍历实测：每档扫满此条数停止；慢盘扫不满时按兜底秒数折算。
DIR_PROBE_SAMPLE = 150_000
DIR_PROBE_MAX_SECONDS = 6.0
DIR_PROBE_SECONDS = DIR_PROBE_MAX_SECONDS
DIR_PROBE_LEVELS = (1, 2, 4, 8)
DIR_PROBE_GAP = 1.0

# MFT 读速与解析实测常量
MFT_PROBE_BYTES = 64 * 1024 * 1024
MFT_TEST_WORKERS = 2
MFT_PROGRESS_GAP = 1.0
PERF_TIMEOUT_S = 150.0


def list_perf_drives() -> dict:
    """列出本机固定磁盘及其按盘保存参数与实际生效参数。"""
    try:
        from .link_find import fixed_drives

        roots = fixed_drives()
    except Exception:  # noqa: BLE001 - 取不到盘符时按空表处理
        roots = []
    items = []
    for root in roots:
        letter = root[:1].upper()
        perf = store.get_drive_perf(letter)
        eff = store.get_drive_effective(letter)
        items.append({"letter": letter, "root": root, **perf, "effective": eff})
    return {"drives": items, "cpu_count": os.cpu_count() or 1}


def guess_drive_root() -> str:
    """未指定盘符时优先取最近快照所在盘，否则回退系统盘。"""
    try:
        from .snapshots_store import list_snapshots

        for snap in list_snapshots():
            root = str(getattr(snap, "root", "") or "")
            if root and _drive_letter_and_root(root):
                return root
    except Exception:  # noqa: BLE001
        pass
    return os.environ.get("SystemDrive", "C:") + "\\"


def _probe_once(
    root: str,
    workers: int,
    cancel: threading.Event | None,
    on_tick: Callable[[float], None] | None = None,
) -> tuple[float, float, float]:
    """用指定线程数扫一段时间，返回 (扫到的条数, 实际用时, 扫描增量内存 MB)。"""
    base_mem = memprobe.tree_private_bytes()
    samples: list[int] = []
    sampled = [0.0]
    deadline = time.perf_counter() + DIR_PROBE_MAX_SECONDS
    seen = [0]
    t0 = time.perf_counter()
    ticked = [0.0]

    def _tick() -> None:
        now = time.perf_counter()
        if now - sampled[0] >= 0.2:
            sampled[0] = now
            samples.append(memprobe.tree_private_bytes())
        if on_tick is None:
            return
        if now - ticked[0] < DIR_PROBE_GAP:
            return
        ticked[0] = now
        on_tick(min(1.0, (now - t0) / DIR_PROBE_MAX_SECONDS))

    def _progress(files: int, _current: str) -> None:
        if files > seen[0]:
            seen[0] = files
        _tick()

    def _stop() -> bool:
        _tick()
        if cancel is not None and cancel.is_set():
            return True
        if seen[0] >= DIR_PROBE_SAMPLE:
            return True
        return time.perf_counter() >= deadline

    try:
        scan_to_snapshot(
            root,
            None,
            workers=workers,
            progress=_progress,
            cancel=_stop,
            no_mft=True,
        )
    except ScanCancelled:
        pass
    except OSError as exc:
        applog.warn(f"directory probe failed | {exc}")
    used = max(1e-6, time.perf_counter() - t0)
    _tick()
    if samples:
        samples.sort()
        idx = max(0, int(len(samples) * 0.9) - 1)
        top = samples[idx]
    else:
        top = base_mem
    extra_mb = max(0.0, (top - base_mem) / (1024.0 * 1024.0))
    return float(seen[0]), used, round(extra_mb, 1)


def measure_dir_threads(
    root: str,
    cancel: threading.Event | None = None,
    on_progress: Callable[[float, int], None] | None = None,
) -> dict:
    """测量不同目录遍历线程数的折算耗时与内存增量。"""
    cores = os.cpu_count() or 4
    levels = [n for n in DIR_PROBE_LEVELS if n <= max(2, cores)]
    if len(levels) < 2:
        levels = [1, 2]
    points: list[list[float]] = []
    mems: list[list[float]] = []
    n_levels = len(levels)
    for idx, workers in enumerate(levels):

        def _tick_level(frac: float, _idx: int = idx) -> None:
            if on_progress is not None:
                on_progress(_idx + frac, n_levels)

        files, used, mem_mb = _probe_once(root, workers, cancel, on_tick=_tick_level)
        if files <= 0:
            continue
        if files >= DIR_PROBE_SAMPLE:
            cost = used
        else:
            cost = used * DIR_PROBE_SAMPLE / files
        points.append([workers, round(cost, 2)])
        mems.append([workers, mem_mb])
        if on_progress is not None:
            on_progress(idx + 1, n_levels)
        if cancel is not None and cancel.is_set():
            break
    return {
        "points": points,
        "mem": mems,
        "sample": DIR_PROBE_SAMPLE,
        "sample_seconds": DIR_PROBE_SECONDS,
        "levels": levels,
        "note": i18n.t(
            "每档扫到 %d 条为止，各档比的是同一片目录；慢盘扫不满时最多等 %d 秒"
            % (DIR_PROBE_SAMPLE, int(DIR_PROBE_MAX_SECONDS)),
            "Each level walks until %d entries; slow disks are cut off at %d s."
            % (DIR_PROBE_SAMPLE, int(DIR_PROBE_MAX_SECONDS)),
        ),
    }


def measure_mft_read_speed(
    drive: str,
    cancel: threading.Event | None = None,
    on_progress: Callable[[str, int, int], None] | None = None,
) -> tuple[float, float]:
    """读一小段主文件表量读速，返回 (抽样用时秒, 外推全表读盘秒)。"""
    cancel_fn = cancel.is_set if cancel is not None else (lambda: False)
    handle = open_volume(drive)
    try:
        boot = parse_boot(read_at(handle, 0, 512))
        runs, usable, _rec = resolve_mft_layout(handle, boot)
        if usable <= 0:
            raise RuntimeError(
                i18n.t("这份卷的 MFT 读不到。", "The volume's MFT is unreadable.")
            )
        probe = max(1, min(usable, MFT_PROBE_BYTES))
        # 用匿名内存映射承载读盘探测缓冲，用完即刻归还操作系统，
        # 避免 64 MB 滞留在 Python 分配器里撑高后续解析阶段的基准内存。
        mm = mmap.mmap(-1, probe)
        try:
            if on_progress is not None:
                on_progress("read", 0, probe)
            t0 = time.perf_counter()
            with memoryview(mm) as mv:
                fill_mft_buffer(
                    handle,
                    boot,
                    mv,
                    runs=runs,
                    usable=probe,
                    drive_letter=drive,
                    apply_usa_now=False,
                    cancel=cancel_fn,
                )
            elapsed = max(1e-6, time.perf_counter() - t0)
            if on_progress is not None:
                on_progress("read", probe, probe)
            return elapsed, usable / (probe / elapsed)
        finally:
            mm.close()
    finally:
        close_handle(handle)


def split_mft_memory_model(total_mb: float, workers: int) -> tuple[float, float]:
    """把实测峰值内存拆为 (固定基数 MB, 每增加 1 个解析线程的增量 MB)。

    进程内多线程零拷贝架构下，MFT 双缓冲与整盘紧凑表为固定基数，每增加一个工作线程
    仅增加 1 个在途记录分片与线程本地解析缓存，并非总内存按线程数倍增。
    """
    total = float(total_mb or 0.0)
    nw = int(workers or 0)
    if total <= 0.0 or nw <= 0:
        return 0.0, 0.0
    per_thread = round(min(6.0, max(0.5, total / (nw * 8.0))), 1)
    if per_thread * nw > total * 0.5:
        per_thread = round(total / (nw * 2.0), 1)
    base_mb = round(max(0.0, total - per_thread * nw), 1)
    return base_mb, per_thread


def measure_mft_parse(
    drive: str,
    cancel: threading.Event | None = None,
    on_progress: Callable[[str, int, int], None] | None = None,
    workers: int = MFT_TEST_WORKERS,
) -> tuple[float, int, int, float, float]:
    """用固定线程数读取并解析全表，返回 (墙钟用时, 线程数, 记录数, 每线程增量 MB, 固定基数 MB)。"""
    cancel_fn = cancel.is_set if cancel is not None else (lambda: False)
    handle = open_volume(drive)
    try:
        boot = parse_boot(read_at(handle, 0, 512))
        gc.collect()
        last = [0.0]

        def _read_mem_pair() -> tuple[float | None, float | None]:
            priv: float | None = None
            ws: float | None = None
            try:
                priv = memprobe.tree_private_bytes() / (1024 * 1024)
            except Exception:  # noqa: BLE001
                priv = None
            try:
                ws_fn = getattr(memprobe, "tree_working_set_bytes", None)
                if callable(ws_fn):
                    ws = ws_fn() / (1024 * 1024)
            except Exception:  # noqa: BLE001
                ws = None
            return priv, ws

        base_priv, base_ws = _read_mem_pair()
        peak_priv = [base_priv or 0.0]
        peak_ws = [base_ws or 0.0]
        sample_lock = threading.Lock()

        def _sample_now() -> None:
            cur_priv, cur_ws = _read_mem_pair()
            with sample_lock:
                if cur_priv is not None and cur_priv > peak_priv[0]:
                    peak_priv[0] = cur_priv
                if cur_ws is not None and cur_ws > peak_ws[0]:
                    peak_ws[0] = cur_ws

        stop_sampler = threading.Event()

        def _sampler_loop() -> None:
            while not stop_sampler.wait(0.05):
                _sample_now()

        sampler = threading.Thread(
            target=_sampler_loop, daemon=True, name="wsmc-perf-mem-sampler"
        )
        sampler.start()

        def _tick(phase: str, done: int, total: int) -> None:
            now = time.perf_counter()
            if now - last[0] < MFT_PROGRESS_GAP and done < total:
                return
            last[0] = now
            _sample_now()
            if on_progress is not None:
                on_progress(phase, done, total)

        t0 = time.perf_counter()
        try:
            result = read_and_parse_mft(
                handle,
                boot,
                drive_letter=drive,
                workers=workers,
                on_bytes=lambda done, total: _tick("parse_read", done, total),
                on_parse=lambda done, total: _tick("parse", done, total),
                cancel=cancel_fn,
            )
            # 在紧凑表结果尚未释放前再补采一次峰值，确保极速完成也能采到
            _sample_now()
        finally:
            stop_sampler.set()
            sampler.join(timeout=1.0)

        elapsed = max(1e-6, time.perf_counter() - t0)
        if on_progress is not None:
            on_progress("parse", 1, 1)
        actual_workers = int(getattr(result, "workers", workers) or workers)
        grown_priv = (peak_priv[0] - base_priv) if base_priv is not None else 0.0
        grown_ws = (peak_ws[0] - base_ws) if base_ws is not None else 0.0
        # 匿名 mmap 双缓冲反映在工作集上、Python 对象反映在私有内存上，取两者较大增量
        grown = max(grown_priv, grown_ws)
        base_mem_mb, per_proc = split_mft_memory_model(grown, actual_workers)
        return (
            elapsed,
            actual_workers,
            int(getattr(result, "n_records", 0) or 0),
            per_proc,
            base_mem_mb,
        )
    finally:
        close_handle(handle)


def compute_mft_proc_suggestion(
    total_read_s: float,
    parse_s: float,
    workers: int,
    per_thread_mb: float = 0.0,
) -> tuple[float, float, int]:
    """根据解析耗时与单线程增量内存，计算 (单线程解析秒, 解析/读盘比, 建议线程数)。

    采用边际时间收益与内存成本平衡：只要再增加 1 个线程带来的解析时间节省
    达到阈值（至少 0.5 秒，且随单线程内存开销上调），就继续增加线程，
    直到再加线程只省零点几秒的拐点。桌面界面与命令行共用此公式。
    """
    single_s = parse_s * max(1, int(workers or 1))
    ratio = single_s / total_read_s if total_read_s > 0 else 0.0
    if single_s <= 0:
        return single_s, ratio, 1
    threshold_s = max(0.5, 0.05 * max(0.0, float(per_thread_mb or 0.0)))
    suggest = 1
    while suggest < _MAX_PROCS:
        gain_s = (single_s / suggest) - (single_s / (suggest + 1))
        if gain_s < threshold_s:
            break
        suggest += 1
    return single_s, ratio, int(suggest)


def run_perf_probe(
    root: str = "",
    *,
    mode: str = "all",
    cancel: threading.Event | None = None,
    on_progress: Callable[[str, float, int], None] | None = None,
    save: bool = True,
    timeout_s: float = PERF_TIMEOUT_S,
) -> dict:
    """同步执行按盘性能实测。

    Args:
        root: 盘符根目录；为空时自动猜测目标盘。
        mode: ``all``（MFT + 目录遍历）/ ``mft`` / ``threads``。
        cancel: 可选取消事件。
        on_progress: 进度回调 ``(phase, done, total)``。
        save: 测完是否保存至设置缓存。
        timeout_s: 超时秒数，<= 0 表示不限时。
    """
    target = str(root or "").strip() or guess_drive_root()
    located = _drive_letter_and_root(target)
    if not located:
        raise ValueError(
            i18n.t(
                "只能测试整个盘符，请选择盘符根目录。",
                "Only a whole drive can be tested; pick the drive root.",
            )
        )
    drive, drive_root = located
    mode = str(mode or "all").strip().lower()
    if mode == "procs":
        mode = "mft"
    elif mode == "walk":
        mode = "threads"
    if mode not in ("all", "mft", "threads"):
        raise ValueError(f"unsupported perf mode: {mode}")

    evt = cancel if cancel is not None else threading.Event()
    timed_out = [False]
    timer: threading.Timer | None = None

    if timeout_s and timeout_s > 0:
        def _on_timeout() -> None:
            timed_out[0] = True
            evt.set()

        timer = threading.Timer(float(timeout_s), _on_timeout)
        timer.daemon = True
        timer.start()

    t_start = time.perf_counter()
    procs_res: dict = {}
    threads_res: dict = {}
    mft_skipped = ""

    try:
        if mode in ("all", "mft"):
            try:
                eligible = bool(can_read_mft_volume(drive_root))
            except Exception:  # noqa: BLE001
                eligible = False
            if not eligible:
                if mode == "mft":
                    raise PermissionError(
                        i18n.t(
                            "需要以管理员身份运行程序，且目标盘符为 NTFS 文件系统。",
                            "Run the program as administrator and target an NTFS drive.",
                        )
                    )
                mft_skipped = i18n.t(
                    "需要以管理员身份运行程序且目标盘为 NTFS，本次只测了目录遍历。",
                    "Administrator rights on an NTFS drive are required; only the directory walk was measured.",
                )
            else:
                probe_s, total_read_s = measure_mft_read_speed(
                    drive, evt, on_progress=on_progress
                )
                if not evt.is_set():
                    parse_s, workers, records, per_proc_mb, base_mem_mb = measure_mft_parse(
                        drive, evt, on_progress=on_progress
                    )
                    if not evt.is_set():
                        single_s, ratio, suggest = compute_mft_proc_suggestion(
                            total_read_s, parse_s, workers, per_thread_mb=per_proc_mb
                        )
                        procs_res = {
                            "mode": "procs",
                            "timed_out": False,
                            "suggest": int(suggest),
                            "ratio": round(ratio, 2),
                            "read_s": round(total_read_s, 2),
                            "probe_s": round(probe_s, 2),
                            "parse_s": round(parse_s, 2),
                            "single_parse_s": round(single_s, 2),
                            "records": int(records),
                            "workers": int(workers),
                            "max_procs": int(_MAX_PROCS),
                            "base_mem_mb": base_mem_mb,
                            "per_proc_mb": per_proc_mb,
                            "peak_mem_mb": round(base_mem_mb + workers * per_proc_mb, 1),
                        }
                        if save:
                            store.save_perf_test(drive, {"procs": procs_res})
                    elif timed_out[0] and total_read_s > 0:
                        procs_res = {
                            "mode": "procs",
                            "timed_out": True,
                            "read_s": round(total_read_s, 2),
                            "probe_s": round(probe_s, 2),
                            "single_parse_s": 0.0,
                        }
                        if save:
                            store.save_perf_test(drive, {"procs": procs_res})

        if mode in ("all", "threads") and not evt.is_set():
            def _dir_prog(done: float, total: int) -> None:
                if on_progress is not None:
                    on_progress("threads", done, total)

            data = measure_dir_threads(drive_root, evt, on_progress=_dir_prog)
            if data.get("points"):
                threads_res = {
                    "mode": "threads",
                    "timed_out": bool(timed_out[0] or evt.is_set()),
                    "points": data.get("points") or [],
                    "mem": data.get("mem") or [],
                    "sample": data.get("sample"),
                    "sample_seconds": data.get("sample_seconds"),
                    "levels": data.get("levels") or [],
                }
                if save and not evt.is_set():
                    store.save_perf_test(drive, {"threads": threads_res})
    finally:
        if timer is not None:
            timer.cancel()

    return {
        "drive": drive,
        "root": drive_root,
        "mode": mode,
        "timed_out": bool(timed_out[0]),
        "timeout_s": int(timeout_s or 0),
        "cancelled": bool(evt.is_set() and not timed_out[0]),
        "mft_skipped": mft_skipped,
        "procs": procs_res,
        "threads": threads_res,
        "elapsed_s": round(time.perf_counter() - t_start, 2),
    }
