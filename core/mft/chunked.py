"""分块双缓冲读取 $MFT：只驻留两块，读下一块时解析上一块。

整表方案要把整份元数据表放进共享内存，百万条记录时要 1.3GB 量级。
改为两块各 256MB 后，读第 k+1 块与解析第 k 块重叠，主进程常驻的只有
这两块内存，收上来的解析结果照常折进紧凑表。

约定：

- 块大小按记录大小对齐，一条记录不跨块，USA 修复仍由解析进程就地完成
- 读线程只在槽空闲时覆盖它，槽的占用计数由收集侧递减到零后放行
- 解析任务按记录区间切分，返回的紧凑结果按派发顺序收集，名字行保持
  记录号递增，建树侧的分组假设不变
"""

from __future__ import annotations

import ctypes
import queue
import threading
import time

from .pack import (
    CompactMftTable,
    CompactNames,
    DirectFoldChunk,
    DirectMftColumns,
)
from .volume import (
    _read_jobs_concurrent,
    close_handle,
    open_volume,
    prefer_overlapped_read,
    read_at_into,
    read_segments_overlapped,
)
from .worker import (
    Cancel,
    InProcBuffer,
    Progress,
    ThreadParsePool,
    _worker_parse_direct,
    open_inproc_buffer_view,
)

_SENTINEL = object()
_SKIP_BLOCK = object()
# 多槽细块环形缓冲：4 × 16 MiB = 64 MiB（比旧 2 × 64 MiB 省一半内存，
# 且首块读完立刻开解，按实际线程数切细避免高核空转）。
DEFAULT_SLOT_BYTES = 16 * 1024 * 1024
DEFAULT_SLOT_COUNT = 4
_CHUNK_RECORDS = 15000
_TASK_TIMEOUT_S = 120.0


class _ChunkSlot:
    """双缓冲的一格：空闲事件加未完成解析任务数。"""

    __slots__ = ("free", "pending")

    def __init__(self) -> None:
        self.free = threading.Event()
        self.free.set()
        self.pending = 0


def plan_chunk_jobs(
    jobs: list[tuple[int, int, int]],
    slot_bytes: int,
    total_bytes: int,
) -> list[list[tuple[int, int, int]]]:
    """把读取任务按块切开，返回每块的 ``(块内偏移, 磁盘偏移, 长度)``。

    一个读取任务可能跨块，跨界处拆成两段，保证每段落在一个块内。
    """
    if slot_bytes <= 0 or total_bytes <= 0:
        return []
    n_blocks = (total_bytes + slot_bytes - 1) // slot_bytes
    out: list[list[tuple[int, int, int]]] = [[] for _ in range(n_blocks)]
    for blob_off, disk_off, length in jobs:
        end = min(blob_off + length, total_bytes)
        if blob_off >= end:
            continue
        pos = blob_off
        while pos < end:
            k = pos // slot_bytes
            block_end = min(end, (k + 1) * slot_bytes)
            out[k].append(
                (pos - k * slot_bytes, disk_off + (pos - blob_off), block_end - pos)
            )
            pos = block_end
    return out


def chunk_record_ranges(
    first_rec: int, last_rec: int, chunk_records: int
) -> list[tuple[int, int]]:
    """把 ``[first_rec, last_rec)`` 切成不超过 ``chunk_records`` 的记录区间。"""
    if last_rec <= first_rec:
        return []
    step = max(1, int(chunk_records))
    out: list[tuple[int, int]] = []
    start = first_rec
    while start < last_rec:
        end = min(last_rec, start + step)
        out.append((start, end))
        start = end
    return out


class ChunkedMftReader:
    """读线程填多槽环形缓冲、解析线程直写列数组、收集线程 O(1) 汇集的流水线。"""

    def __init__(
        self,
        *,
        shm: InProcBuffer,
        slot_bytes: int,
        n_records: int,
        rec_size: int,
        drive_letter: str,
        pool: ThreadParsePool,
        workers: int,
        read_threads: int | None = None,
        bytes_per_sector: int = 0,
        cluster_size: int = 4096,
        progress: Progress | None = None,
        cancel: Cancel | None = None,
        timer: object | None = None,
        chunk_records: int | None = None,
        bitmap: bytes | None = None,
    ) -> None:
        self._shm = shm
        self._slot_bytes = slot_bytes
        self._n = n_records
        self._rec = rec_size
        self._drive = drive_letter
        self._pool = pool
        self._workers = max(1, int(workers))
        # MFT 读盘线程数：实测固态上加线程反而更慢，默认 1
        self._read_threads = max(1, int(read_threads)) if read_threads else 1
        self._bps = max(0, int(bytes_per_sector))
        self._cluster = int(cluster_size)
        self._progress = progress
        self._cancel = cancel
        self._timer = timer
        self._bitmap = bitmap
        self._num_slots = max(2, shm.size // max(1, slot_bytes))
        # 按实际工作线程数动态切分每块，确保高核 CPU 全部核心满载无空转
        if chunk_records is not None:
            self._chunk_records = max(1, int(chunk_records))
        else:
            block_recs = max(1, slot_bytes // max(1, rec_size))
            target_slices = max(self._workers * 2, 4)
            self._chunk_records = max(512, (block_recs + target_slices - 1) // target_slices)
        self._slots = [_ChunkSlot() for _ in range(self._num_slots)]
        self._lock = threading.Lock()
        self._q: queue.Queue = queue.Queue()
        self._err: BaseException | None = None
        self._stop = threading.Event()
        self._done_recs = 0
        # 生产级纯读盘墙钟耗时累计（不含等待解析释放槽位的时间）
        self.read_io_seconds: float = 0.0
        # 默认逐段同步读；置 WSMC_OVERLAPPED=1 且在固态上才走异步提交
        self._overlapped = prefer_overlapped_read(drive_letter)

    # ---- 读线程 -------------------------------------------------

    def _block_ranges(self, k: int) -> list[tuple[int, int]]:
        first = (k * self._slot_bytes) // self._rec
        last = min(self._n, ((k + 1) * self._slot_bytes) // self._rec)
        return chunk_record_ranges(first, last, self._chunk_records)

    def _clear_gaps(
        self,
        shm_mv: memoryview,
        base: int,
        segs: list[tuple[int, int, int]],
        block_bytes: int,
    ) -> None:
        """就地清零本块未被读取任务覆盖的区间，零临时 bytes 分配。"""
        if block_bytes <= 0:
            return
        covered = sorted(
            (min(off, block_bytes), min(off + length, block_bytes))
            for off, _disk, length in segs
        )

        def _zero(lo_off: int, hi_off: int) -> None:
            ln = hi_off - lo_off
            if ln <= 0:
                return
            sub = shm_mv[base + lo_off : base + hi_off]
            try:
                c_arr = (ctypes.c_char * ln).from_buffer(sub)
                ctypes.memset(ctypes.addressof(c_arr), 0, ln)
                del c_arr
            finally:
                sub.release()

        pos = 0
        for lo, hi in covered:
            if hi <= pos:
                continue
            if lo > pos:
                _zero(pos, lo)
            pos = hi
        if pos < block_bytes:
            _zero(pos, block_bytes)

    def _read_loop(
        self,
        blocks: list[list[tuple[int, int, int]]],
        columns: DirectMftColumns,
    ) -> None:
        span_start = getattr(self._timer, "span_start", None)
        span_end = getattr(self._timer, "span_end", None)
        handle = None
        num_slots = self._num_slots
        try:
            t_io0 = time.perf_counter()
            handle = open_volume(self._drive, overlapped=self._overlapped)
            self.read_io_seconds += time.perf_counter() - t_io0
            if span_start:
                span_start("mft_read")
            for k, segs in enumerate(blocks):
                if self._stop.is_set():
                    raise InterruptedError("cancelled")
                ranges = self._block_ranges(k)
                if not ranges:
                    continue
                # 整块被位图过滤掉时零读盘、零派发，直接推进进度
                if not segs:
                    skipped_recs = ranges[-1][1] - ranges[0][0]
                    self._q.put((_SKIP_BLOCK, skipped_recs))
                    continue

                slot_idx = k % num_slots
                slot = self._slots[slot_idx]
                while not slot.free.wait(0.2):
                    if self._stop.is_set() or (
                        self._cancel and self._cancel()
                    ):
                        raise InterruptedError("cancelled")
                if self._stop.is_set():
                    raise InterruptedError("cancelled")
                slot.free.clear()
                base = slot_idx * self._slot_bytes
                block_first = (k * self._slot_bytes) // self._rec
                block_bytes = min(
                    self._slot_bytes, self._n * self._rec - k * self._slot_bytes
                )
                with self._lock:
                    slot.pending = len(ranges)
                t_io0 = time.perf_counter()
                with open_inproc_buffer_view(self._shm.name) as shm_mv:
                    self._clear_gaps(shm_mv, base, segs, block_bytes)
                    if self._overlapped:
                        read_segments_overlapped(
                            handle,
                            segs,
                            shm_mv,
                            base,
                            cancel=self._cancel,
                        )
                    elif self._read_threads > 1 and len(segs) > 1:
                        _read_jobs_concurrent(
                            self._drive,
                            shm_mv,
                            [
                                (base + off, disk_off, length)
                                for off, disk_off, length in segs
                            ],
                            cancel=self._cancel,
                            total_est=block_bytes,
                            threads=self._read_threads,
                        )
                    else:
                        for off, disk_off, length in segs:
                            read_at_into(handle, disk_off, shm_mv, base + off, length)
                self.read_io_seconds += time.perf_counter() - t_io0
                for first_rec, last_rec in ranges:
                    if self._cancel and self._cancel():
                        raise InterruptedError("cancelled")
                    seg_base = base + (first_rec - block_first) * self._rec
                    args = (
                        self._shm.name,
                        self._shm.size,
                        seg_base,
                        first_rec,
                        last_rec,
                        self._rec,
                        self._bps,
                        self._cluster,
                        columns,
                        self._bitmap,
                    )
                    ar = self._pool.apply_async(_worker_parse_direct, (args,))
                    self._q.put((slot, ar))
        except BaseException as exc:  # noqa: BLE001
            self._err = exc
        finally:
            if handle is not None:
                close_handle(handle)
            if span_end:
                span_end("mft_read")
            self._q.put(_SENTINEL)

    # ---- 收集 ---------------------------------------------------

    def run(self, jobs: list[tuple[int, int, int]]) -> CompactMftTable:
        """读满全部块并收齐解析结果，返回携带直通列的紧凑表。"""
        n = self._n
        if n <= 0:
            return CompactMftTable(n_records=0, meta=b"", names=CompactNames())

        blocks = plan_chunk_jobs(jobs, self._slot_bytes, n * self._rec)
        if not blocks:
            return CompactMftTable(n_records=0, meta=b"", names=CompactNames())

        span_start = getattr(self._timer, "span_start", None)
        span_end = getattr(self._timer, "span_end", None)

        columns = DirectMftColumns.allocate(n)
        fold_chunks: list[DirectFoldChunk] = []
        all_links: list[tuple[int, str]] = []
        all_tags: list[tuple[int, int]] = []
        done = 0
        if span_start:
            span_start("mft_parse")

        reader = threading.Thread(
            target=self._read_loop,
            args=(blocks, columns),
            name="mft-chunk-reader",
            daemon=True,
        )
        reader.start()
        try:
            while True:
                if self._cancel and self._cancel():
                    raise InterruptedError("cancelled")
                item = self._q.get()
                if item is _SENTINEL:
                    break
                slot, ar = item
                if slot is _SKIP_BLOCK:
                    done += int(ar)
                    if self._progress is not None:
                        self._progress(done, n)
                    continue
                waited = 0.0
                while True:
                    try:
                        (
                            _start,
                            count,
                            fold_chunk,
                            link_targets,
                            tags,
                            ext_bases,
                            ext_attrs,
                            size_overflow,
                        ) = ar.get(timeout=1.0)
                        break
                    except TimeoutError:
                        waited += 1.0
                        if self._cancel and self._cancel():
                            raise InterruptedError("cancelled")
                        if waited >= _TASK_TIMEOUT_S:
                            raise TimeoutError("解析任务迟迟没有返回")
                if fold_chunk is not None:
                    fold_chunks.append(fold_chunk)
                if link_targets:
                    all_links.extend(link_targets)
                if tags:
                    all_tags.extend(tags)
                if ext_bases:
                    columns.base_of.update(ext_bases)
                if ext_attrs:
                    columns.ext_attrs.extend(ext_attrs)
                if size_overflow:
                    columns.size_overflow = True
                done += count
                if self._progress is not None:
                    self._progress(done, n)
                with self._lock:
                    slot.pending -= 1
                    if slot.pending <= 0:
                        slot.free.set()
            if self._err is not None:
                raise self._err
        finally:
            if span_end:
                span_end("mft_parse")
            self._stop.set()
            for slot in self._slots:
                slot.free.set()
            reader.join(timeout=30.0)

        if self._progress is not None:
            self._progress(n, n)
        return CompactMftTable(
            n_records=n,
            meta=b"",
            names=CompactNames(),
            fold=None,
            link_targets=all_links,
            reparse_tags=all_tags,
            columns=columns,
            fold_chunks=fold_chunks,
        )
