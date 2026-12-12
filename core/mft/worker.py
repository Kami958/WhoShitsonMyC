"""MFT 线程池工作单元：单段零拷贝解析、串行解析与线程池生命周期管理。"""

from __future__ import annotations

from array import array
import concurrent.futures
import mmap
import struct
import threading
import uuid
from contextlib import contextmanager
from collections.abc import Callable, Iterator

from .pack import (
    CompactMftTable,
    CompactNames,
    DirectFoldChunk,
    DirectMftColumns,
    _ACTUAL_NONE,
    _F_IN_USE,
    _F_IS_DIR,
    _F_NONE,
    _F_REPARSE,
    _META,
    _META_SIZE,
    _pack_chunk,
)
from .parse import (
    ACTUAL_SRC_ALLOC,
    ACTUAL_SRC_COMPRESSED,
    ACTUAL_SRC_NONE,
    ACTUAL_SRC_RESIDENT,
    ACTUAL_SRC_SPARSE,
    ACTUAL_SRC_WOF,
    ATTR_DATA,
    ATTR_FILE_NAME,
    ATTR_REPARSE_POINT,
    ATTR_STANDARD_INFORMATION,
    FILE_ATTRIBUTE_DIRECTORY,
    FILE_ATTRIBUTE_REPARSE_POINT,
    IO_REPARSE_TAG_WOF,
    ParsedRecord,
    _FILETIME_EPOCH,
    _NONRES_FLAG_COMPRESSED,
    _SHAPE_SPARSE,
    _WOF_STREAM_BYTES,
    _run_bytes,
    parse_record,
    parse_reparse_target,
)
from .procs import _MAX_PROCS, _RECORDS_PER_PROC, choose_mft_procs

_U16 = struct.Struct("<H").unpack_from
_U32 = struct.Struct("<I").unpack_from
_U64 = struct.Struct("<Q").unpack_from
_I64 = struct.Struct("<q").unpack_from
_FILE_MAGIC_U32 = 0x454C4946  # b"FILE" little-endian
_SIZE_LIMIT = 1 << 62
_U16_SEP = b"\x00\x00"

# 进程内零拷贝缓冲区登记表（供解析工作线程按名称零拷贝访问）
_INPROC_LOCK = threading.Lock()
_INPROC_BUFFERS: dict[str, "InProcBuffer"] = {}


class InProcBuffer:
    """进程内零拷贝缓冲区，供 MFT 读盘与解析线程直接共享。

    按字节数分配时使用操作系统匿名内存映射（``mmap.mmap(-1, size)``），
    关闭时立即将整块内存归还操作系统，避免 Python 3.14 无锁分配器长期滞留大块堆内存。
    采用视图引用计数，确保中途取消时即使工作线程尚握有 memoryview，
    也会在最后一个视图释放时安全关闭 mmap，绝不因 BufferError 泄漏内存映射。
    """

    __slots__ = ("name", "buf", "size", "_owns_mmap", "_closed", "_refcount", "_close_pending")

    def __init__(self, data: bytearray | int) -> None:
        if isinstance(data, int):
            size = max(0, int(data))
            if size > 0:
                self.buf: bytearray | mmap.mmap | None = mmap.mmap(-1, size)
                self._owns_mmap = True
            else:
                self.buf = bytearray()
                self._owns_mmap = False
            self.size = size
        else:
            self.buf = data
            self.size = len(data)
            self._owns_mmap = False
        self.name = f"__inproc_mft_{uuid.uuid4().hex}"
        self._closed = False
        self._refcount = 0
        self._close_pending = False
        with _INPROC_LOCK:
            _INPROC_BUFFERS[self.name] = self

    def _finalize_backing(self) -> None:
        buf = self.buf
        self.buf = None
        if self._owns_mmap and buf is not None:
            try:
                buf.close()
            except Exception:  # noqa: BLE001
                pass

    def close(self) -> None:
        should_finalize = False
        with _INPROC_LOCK:
            if self._closed:
                return
            self._closed = True
            _INPROC_BUFFERS.pop(self.name, None)
            if self._refcount == 0:
                should_finalize = True
            else:
                self._close_pending = True
        if should_finalize:
            self._finalize_backing()

    def unlink(self) -> None:
        self.close()


@contextmanager
def open_inproc_buffer_view(buf_name: str) -> Iterator[memoryview]:
    """线程安全地借用进程内缓冲区 memoryview，归还时按需兜底关闭待销毁的 mmap。"""
    with _INPROC_LOCK:
        entry = _INPROC_BUFFERS.get(buf_name)
        if entry is None or entry._closed or entry.buf is None:
            raise KeyError(f"in-proc MFT buffer not found: {buf_name}")
        entry._refcount += 1
        backing = entry.buf
    mv = memoryview(backing)
    try:
        yield mv
    finally:
        mv.release()
        should_finalize = False
        with _INPROC_LOCK:
            entry._refcount -= 1
            if entry._refcount == 0 and entry._close_pending:
                entry._close_pending = False
                should_finalize = True
        if should_finalize:
            entry._finalize_backing()


class _ThreadAsyncResult:
    """将 ``concurrent.futures.Future`` 适配为带 ``get(timeout=...)`` 的异步结果句柄。"""

    __slots__ = ("_fut",)

    def __init__(self, fut: concurrent.futures.Future) -> None:
        self._fut = fut

    def get(self, timeout: float | None = None):
        try:
            return self._fut.result(timeout=timeout)
        except concurrent.futures.TimeoutError as exc:
            raise TimeoutError("thread parse task timed out") from exc


class ThreadParsePool:
    """MFT 并发解析线程池。"""

    is_thread_pool = True

    def __init__(self, workers: int) -> None:
        self._workers = max(1, int(workers))
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=self._workers,
            thread_name_prefix="wsmc-mft-parse",
        )
        self._closed = False

    def apply_async(self, func, args=()):
        return _ThreadAsyncResult(self._executor.submit(func, *args))

    def imap_unordered(self, func, iterable, chunksize: int = 1):  # noqa: ARG002
        futs = [self._executor.submit(func, item) for item in iterable]
        for fut in concurrent.futures.as_completed(futs):
            yield fut.result()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._executor.shutdown(wait=False)

    def terminate(self) -> None:
        if not self._closed:
            self._closed = True
            self._executor.shutdown(wait=False, cancel_futures=True)

    def join(self) -> None:
        self._executor.shutdown(wait=True)


def _worker_parse_range(
    args: tuple,
) -> tuple[int, bytes, object, list[tuple[int, str]], list[tuple[int, int]]]:
    """工作线程入口：从进程内零拷贝缓冲解析 [start, end) 条记录。

    返回 ``(start, meta_bytes, names, link_targets, tags)``。边解析边打包，避免整段 ParsedRecord 峰值。
    后两项是旁路：链接目标与重解析标签，只有少数记录有值，不占主表宽度。

    参数可两形式：整表七元组 ``(buf_name, size, start, end, rec, bps, cluster)``，
    记录 i 落在 ``i * rec``；分块八元组多一个 ``buf_base``，记录 i 落在
    ``buf_base + (i - start) * rec``。

    ``bytes_per_sector > 0`` 时先就地 USA（pipeline 读入时未修），再筛 free / 解析。
    """
    if len(args) == 8:
        (
            buf_name,
            buf_size,
            buf_base,
            start,
            end,
            rec_size,
            bytes_per_sector,
            cluster_size,
        ) = args
        base_rec = start
    else:
        buf_name, buf_size, start, end, rec_size, bytes_per_sector, cluster_size = (
            args
        )
        buf_base = 0
        base_rec = 0

    count = end - start
    out_buf = bytearray(count * _META_SIZE)
    names = CompactNames()
    link_targets: list[tuple[int, str]] = []
    tags: list[tuple[int, int]] = []

    apply_usa = None
    if bytes_per_sector > 0:
        from .volume import apply_usa as _apply_usa

        apply_usa = _apply_usa

    # 每个工作线程经引用计数借用独立 memoryview，避免取消关闭与读取线程冲突
    with open_inproc_buffer_view(buf_name) as buf_mv:
        mv = buf_mv[:buf_size]
        try:
            for rel, i in enumerate(range(start, end)):
                off = buf_base + (i - base_rec) * rec_size
                # flags@0x16 不在扇区尾，USA 前即可筛 free / 非 FILE
                if (
                    off + 0x18 > buf_size
                    or mv[off : off + 4] != b"FILE"
                    or (mv[off + 0x16] & 0x01) == 0
                ):
                    _META.pack_into(
                        out_buf,
                        rel * _META_SIZE,
                        _F_NONE,
                        0,
                        0,
                        0,
                        0,
                        _ACTUAL_NONE,
                    )
                    continue
                # pipeline：读入后未 USA，parse 前就地修
                if apply_usa is not None:
                    apply_usa(
                        mv, bytes_per_sector, start=off, length=rec_size
                    )
                rec_mv = mv[off : off + rec_size]
                try:
                    rec = parse_record(rec_mv, i, cluster_size)
                finally:
                    rec_mv.release()
                if rec is None:
                    _META.pack_into(
                        out_buf,
                        rel * _META_SIZE,
                        _F_NONE,
                        0,
                        0,
                        0,
                        0,
                        _ACTUAL_NONE,
                    )
                    continue
                flags = 0
                if rec.in_use:
                    flags |= _F_IN_USE
                if rec.is_directory:
                    flags |= _F_IS_DIR
                if rec.has_reparse:
                    flags |= _F_REPARSE
                fns = rec.file_names
                if fns and len(fns) > 0xFFFF:
                    fns = fns[:0xFFFF]
                _META.pack_into(
                    out_buf,
                    rel * _META_SIZE,
                    flags,
                    rec.actual_src,
                    rec.base_record & 0xFFFFFFFFFFFFFFFF,
                    rec.mtime & 0xFFFFFFFF,
                    rec.data_size & 0xFFFFFFFFFFFFFFFF,
                    _ACTUAL_NONE
                    if rec.actual_size is None
                    else rec.actual_size,
                )
                if rec.reparse_tag:
                    tags.append((i, rec.reparse_tag & 0xFFFFFFFF))
                if rec.link_target:
                    link_targets.append((i, rec.link_target))
                for fn in fns or ():
                    names.add(
                        i,
                        fn.parent_ref,
                        fn.allocated_size,
                        fn.real_size,
                        fn.flags,
                        fn.namespace,
                        fn.name,
                    )
        finally:
            mv.release()
    return start, bytes(out_buf), names, link_targets, tags


def _worker_parse_direct(
    args: tuple,
) -> tuple[
    int,
    int,
    DirectFoldChunk | None,
    list[tuple[int, str]],
    list[tuple[int, int]],
    list[tuple[int, int]],
    list[tuple[int, int, int, int, int, int]],
    bool,
]:
    """零中间对象直通解析工作单元：直接写共享列 memoryview 并产出已折叠名字分片。

    与旧路径的差异：
    - 不构造 ``ParsedRecord`` / ``FileNameAttr``，不打/拆 30B meta；
    - 经线程独占 ``memoryview`` 写互不重叠区间，Python 3.14t 下零对象临界区竞争；
    - 在并发线程内直接完成 DOS 短名过滤、同记录去重与整片批量 UTF-16LE→UTF-8 转码。
    """
    if len(args) == 10:
        (
            buf_name,
            buf_size,
            buf_base,
            start,
            end,
            rec_size,
            bps,
            cluster_size,
            columns,
            _bitmap,
        ) = args
    else:
        (
            buf_name,
            buf_size,
            buf_base,
            start,
            end,
            rec_size,
            bps,
            cluster_size,
            columns,
        ) = args

    u16 = _U16
    u32 = _U32
    u64 = _U64
    i64 = _I64
    magic_u32 = _FILE_MAGIC_U32
    size_limit = _SIZE_LIMIT
    ft_epoch = _FILETIME_EPOCH
    wof_bytes = _WOF_STREAM_BYTES
    sep = _U16_SEP

    fn_child = array("i")
    fn_parent = array("i")
    fn_real = array("q")
    fn_ns = bytearray()
    u16_buf = bytearray()
    u16_lens = array("H")
    child_append = fn_child.append
    parent_append = fn_parent.append
    real_append = fn_real.append
    ns_append = fn_ns.append
    u16_extend = u16_buf.extend
    u16_len_append = u16_lens.append

    link_targets: list[tuple[int, str]] = []
    tags: list[tuple[int, int]] = []
    ext_bases: list[tuple[int, int]] = []
    ext_attrs: list[tuple[int, int, int, int, int, int]] = []
    size_overflow = False

    fn_list: list[tuple[int, int, int, int, int]] = []
    sparse_segs: list[tuple[int, int]] = []

    mv_live = memoryview(columns.live)
    mv_dir = memoryview(columns.is_dir)
    mv_dsz = memoryview(columns.data_size)
    mv_mt = memoryview(columns.mtime)
    mv_act = memoryview(columns.actual_size)
    mv_src = memoryview(columns.actual_src)

    try:
        with open_inproc_buffer_view(buf_name) as buf_mv:
            mv = buf_mv[:buf_size]
            try:
                i = start
                while i < end:
                    # 已读入内存的数据块一律以记录头魔数与自身占用标志为准，
                    # 不再逐位盲信 $BITMAP，避免活动盘异步刷盘导致漏扫刚建文件。
                    rec_off = buf_base + (i - start) * rec_size
                    rec_end = rec_off + rec_size
                    if rec_end > buf_size or rec_size < 0x30:
                        i += 1
                        continue
                    if u32(mv, rec_off)[0] != magic_u32:
                        i += 1
                        continue
                    rec_flags = u16(mv, rec_off + 0x16)[0]
                    if (rec_flags & 0x01) == 0:
                        i += 1
                        continue

                    # 内联就地 USA 修复，避免函数调用与临时切片
                    if bps > 0:
                        usa_off = u16(mv, rec_off + 0x04)[0]
                        usa_cnt = u16(mv, rec_off + 0x06)[0]
                        if usa_off and usa_cnt >= 2 and usa_off + usa_cnt * 2 <= rec_size:
                            if usa_cnt == 3 and bps * 2 <= rec_size:
                                s0 = rec_off + usa_off + 2
                                d0 = rec_off + bps - 2
                                d1 = rec_off + bps * 2 - 2
                                mv[d0] = mv[s0]
                                mv[d0 + 1] = mv[s0 + 1]
                                mv[d1] = mv[s0 + 2]
                                mv[d1 + 1] = mv[s0 + 3]
                            else:
                                for s_idx in range(usa_cnt - 1):
                                    sec_end = (s_idx + 1) * bps
                                    if sec_end > rec_size:
                                        break
                                    src_p = rec_off + usa_off + 2 + s_idx * 2
                                    dst_p = rec_off + sec_end - 2
                                    mv[dst_p] = mv[src_p]
                                    mv[dst_p + 1] = mv[src_p + 1]

                    is_dir = bool(rec_flags & 0x02)
                    base = u64(mv, rec_off + 0x20)[0] & 0x0000FFFFFFFFFFFF
                    mtime = 0
                    data_size = 0
                    has_reparse = False
                    reparse_tag = 0
                    link_target = ""
                    main_alloc: int | None = None
                    main_compressed: int | None = None
                    wof_alloc: int | None = None
                    main_sparse = False
                    wof_seen = False
                    has_resident_data = False
                    fn_list.clear()
                    if sparse_segs:
                        sparse_segs.clear()

                    off = rec_off + u16(mv, rec_off + 0x14)[0]
                    while off + 8 <= rec_end:
                        atype = u32(mv, off)[0]
                        if atype == 0xFFFFFFFF:
                            break
                        alen = u32(mv, off + 4)[0]
                        if alen < 8 or off + alen > rec_end:
                            break
                        non_res = mv[off + 8]

                        if atype == ATTR_FILE_NAME:
                            if non_res == 0:
                                vsize = u32(mv, off + 0x10)[0]
                                voff = u16(mv, off + 0x14)[0]
                                fn_v = off + voff
                                if voff and vsize >= 0x42 and fn_v + vsize <= rec_end:
                                    nlen = mv[fn_v + 0x40]
                                    ns_s = fn_v + 0x42
                                    ns_e = ns_s + nlen * 2
                                    if ns_e <= fn_v + vsize:
                                        p_ref = u64(mv, fn_v)[0] & 0x0000FFFFFFFFFFFF
                                        f_real = i64(mv, fn_v + 0x30)[0]
                                        if f_real < 0:
                                            f_real = 0
                                        elif f_real > size_limit:
                                            f_real = 0
                                            size_overflow = True
                                        f_flags = u32(mv, fn_v + 0x38)[0]
                                        if f_flags & FILE_ATTRIBUTE_REPARSE_POINT:
                                            has_reparse = True
                                        if f_flags & FILE_ATTRIBUTE_DIRECTORY:
                                            is_dir = True
                                        fn_list.append(
                                            (p_ref, f_real, mv[fn_v + 0x41], ns_s, ns_e)
                                        )
                        elif atype == ATTR_DATA:
                            name_len = mv[off + 9]
                            if name_len == 0:
                                if non_res == 0:
                                    vsize = u32(mv, off + 0x10)[0]
                                    if vsize > data_size:
                                        data_size = vsize
                                    has_resident_data = True
                                elif alen >= 0x40 and off + 0x40 <= rec_end:
                                    rs = i64(mv, off + 0x30)[0]
                                    if rs > data_size:
                                        data_size = rs
                                    vcn = u64(mv, off + 0x10)[0]
                                    attr_flags = u16(mv, off + 0x0C)[0]
                                    if main_alloc is None and vcn == 0:
                                        a = i64(mv, off + 0x28)[0]
                                        if a >= 0:
                                            main_alloc = a
                                            if attr_flags & _SHAPE_SPARSE:
                                                main_sparse = True
                                    if attr_flags & _SHAPE_SPARSE:
                                        main_sparse = True
                                        ro = u16(mv, off + 0x20)[0]
                                        if ro and off + ro < rec_end:
                                            sparse_segs.append((off + ro, off + alen))
                                    if (attr_flags & _NONRES_FLAG_COMPRESSED) and vcn == 0:
                                        if alen >= 0x48 and off + 0x48 <= rec_end:
                                            c = i64(mv, off + 0x40)[0]
                                            if c >= 0:
                                                main_compressed = c
                            elif name_len == 17:
                                name_off = u16(mv, off + 0x0A)[0]
                                s_off = off + name_off
                                if (
                                    name_off
                                    and s_off + 34 <= rec_end
                                    and mv[s_off : s_off + 34] == wof_bytes
                                ):
                                    wof_seen = True
                                    if non_res == 0:
                                        wof_alloc = 0
                                    elif (
                                        alen >= 0x30
                                        and off + 0x30 <= rec_end
                                        and u64(mv, off + 0x10)[0] == 0
                                    ):
                                        a = i64(mv, off + 0x28)[0]
                                        if a >= 0:
                                            wof_alloc = a
                        elif atype == ATTR_STANDARD_INFORMATION:
                            if non_res == 0:
                                vsize = u32(mv, off + 0x10)[0]
                                voff = u16(mv, off + 0x14)[0]
                                base_off = off + voff
                                need = 0x28 if vsize >= 0x28 else vsize
                                if voff and base_off + need <= rec_end:
                                    if vsize >= 0x18:
                                        ft = u64(mv, base_off + 0x10)[0]
                                        if ft > ft_epoch:
                                            mtime = (ft - ft_epoch) // 10_000_000
                                    if vsize >= 0x28:
                                        fa = u32(mv, base_off + 0x20)[0]
                                        if fa & FILE_ATTRIBUTE_REPARSE_POINT:
                                            has_reparse = True
                                        if fa & FILE_ATTRIBUTE_DIRECTORY:
                                            is_dir = True
                        elif atype == ATTR_REPARSE_POINT:
                            has_reparse = True
                            if non_res == 0:
                                vsize = u32(mv, off + 0x10)[0]
                                voff = u16(mv, off + 0x14)[0]
                                rp_off = off + voff
                                if voff and vsize >= 4 and rp_off + 4 <= rec_end:
                                    reparse_tag = u32(mv, rp_off)[0]
                                if voff and vsize >= 16 and rp_off + vsize <= rec_end:
                                    link_target = parse_reparse_target(
                                        mv[rp_off : rp_off + vsize], reparse_tag
                                    )

                        off += alen

                    if is_dir:
                        actual_size: int | None = None
                        actual_src = ACTUAL_SRC_NONE
                    elif wof_seen or reparse_tag == IO_REPARSE_TAG_WOF:
                        actual_size = wof_alloc
                        actual_src = (
                            ACTUAL_SRC_WOF if wof_alloc is not None else ACTUAL_SRC_NONE
                        )
                    elif main_compressed is not None:
                        actual_size = main_compressed
                        actual_src = ACTUAL_SRC_COMPRESSED
                    elif main_sparse:
                        if sparse_segs:
                            sp_tot = 0
                            for seg_s, seg_e in sparse_segs:
                                sp_tot += _run_bytes(mv, seg_s, seg_e, cluster_size)
                            actual_size = sp_tot
                            actual_src = ACTUAL_SRC_SPARSE
                        else:
                            actual_size = None
                            actual_src = ACTUAL_SRC_NONE
                    elif main_alloc is not None:
                        actual_size = main_alloc
                        actual_src = ACTUAL_SRC_ALLOC
                    elif has_resident_data:
                        actual_size = 0
                        actual_src = ACTUAL_SRC_RESIDENT
                    else:
                        actual_size = None
                        actual_src = ACTUAL_SRC_NONE

                    mt32 = mtime & 0xFFFFFFFF
                    if base != 0 and base != i:
                        flags_b = _F_IN_USE
                        if is_dir:
                            flags_b |= _F_IS_DIR
                        if has_reparse:
                            flags_b |= _F_REPARSE
                        ext_bases.append((i, base))
                        ext_attrs.append(
                            (
                                i,
                                flags_b,
                                mt32,
                                data_size,
                                _ACTUAL_NONE if actual_size is None else actual_size,
                                actual_src,
                            )
                        )
                    else:
                        mv_live[i] = 1
                        if is_dir:
                            mv_dir[i] = 1
                        if data_size > 0:
                            if data_size <= size_limit:
                                mv_dsz[i] = data_size
                            else:
                                size_overflow = True
                        if mt32:
                            mv_mt[i] = mt32
                        if actual_size is not None and actual_size >= 0:
                            if actual_size <= size_limit:
                                mv_act[i] = actual_size
                                mv_src[i] = actual_src
                            else:
                                size_overflow = True

                    if reparse_tag:
                        tags.append((i, reparse_tag & 0xFFFFFFFF))
                    if link_target:
                        link_targets.append((i, link_target))

                    # 同记录内先过滤 DOS 短名并去重，同时保留命名空间供跨扩展记录二次去重
                    n_fn = len(fn_list)
                    if n_fn == 1:
                        p_ref, f_real, ns_v, ns_s, ns_e = fn_list[0]
                        if p_ref > 0x7FFFFFFF:
                            p_ref = 0x7FFFFFFF
                        child_append(i)
                        parent_append(p_ref)
                        real_append(f_real)
                        ns_append(ns_v & 0xFF)
                        u16_extend(mv[ns_s:ns_e])
                        u16_extend(sep)
                        u16_len_append(ns_e - ns_s)
                    elif n_fn == 2:
                        a0 = fn_list[0]
                        a1 = fn_list[1]
                        ns0 = a0[2]
                        ns1 = a1[2]
                        if ns0 == 2 and (ns1 == 0 or ns1 == 1 or ns1 == 3):
                            p_ref, f_real, _ns, ns_s, ns_e = a1
                            if p_ref > 0x7FFFFFFF:
                                p_ref = 0x7FFFFFFF
                            child_append(i)
                            parent_append(p_ref)
                            real_append(f_real)
                            ns_append(ns1 & 0xFF)
                            u16_extend(mv[ns_s:ns_e])
                            u16_extend(sep)
                            u16_len_append(ns_e - ns_s)
                        elif ns1 == 2 and (ns0 == 0 or ns0 == 1 or ns0 == 3):
                            p_ref, f_real, _ns, ns_s, ns_e = a0
                            if p_ref > 0x7FFFFFFF:
                                p_ref = 0x7FFFFFFF
                            child_append(i)
                            parent_append(p_ref)
                            real_append(f_real)
                            ns_append(ns0 & 0xFF)
                            u16_extend(mv[ns_s:ns_e])
                            u16_extend(sep)
                            u16_len_append(ns_e - ns_s)
                        else:
                            p0 = a0[0] if a0[0] <= 0x7FFFFFFF else 0x7FFFFFFF
                            child_append(i)
                            parent_append(p0)
                            real_append(a0[1])
                            ns_append(ns0 & 0xFF)
                            u16_extend(mv[a0[3] : a0[4]])
                            u16_extend(sep)
                            u16_len_append(a0[4] - a0[3])
                            p1 = a1[0] if a1[0] <= 0x7FFFFFFF else 0x7FFFFFFF
                            if not (p1 == p0 and mv[a1[3] : a1[4]] == mv[a0[3] : a0[4]]):
                                child_append(i)
                                parent_append(p1)
                                real_append(a1[1])
                                ns_append(ns1 & 0xFF)
                                u16_extend(mv[a1[3] : a1[4]])
                                u16_extend(sep)
                                u16_len_append(a1[4] - a1[3])
                    elif n_fn > 2:
                        if n_fn > 0xFFFF:
                            del fn_list[0xFFFF:]
                        has_win = False
                        for item in fn_list:
                            ns_v = item[2]
                            if ns_v == 0 or ns_v == 1 or ns_v == 3:
                                has_win = True
                                break
                        seen: set[tuple[int, bytes]] = set()
                        for p_ref, f_real, ns_v, ns_s, ns_e in fn_list:
                            if has_win and ns_v == 2:
                                continue
                            if p_ref > 0x7FFFFFFF:
                                p_ref = 0x7FFFFFFF
                            raw_nm = bytes(mv[ns_s:ns_e])
                            key = (p_ref, raw_nm)
                            if key in seen:
                                continue
                            seen.add(key)
                            child_append(i)
                            parent_append(p_ref)
                            real_append(f_real)
                            ns_append(ns_v & 0xFF)
                            u16_extend(raw_nm)
                            u16_extend(sep)
                            u16_len_append(ns_e - ns_s)

                    i += 1
            finally:
                mv.release()
    finally:
        mv_live.release()
        mv_dir.release()
        mv_dsz.release()
        mv_mt.release()
        mv_act.release()
        mv_src.release()

    fn_count = len(fn_child)
    fold_chunk: DirectFoldChunk | None
    if fn_count == 0:
        fold_chunk = None
    else:
        decoded = u16_buf.decode("utf-16-le", "replace")
        if decoded.count("\x00") == fn_count:
            utf8_blob = decoded[:-1].encode("utf-8", "replace")
        else:
            # 极罕见损坏记录内含 U+0000：按每条 UTF-16 字节长度安全切分并清掉 NUL
            safe_parts: list[str] = []
            pos = 0
            for ln in u16_lens:
                part = u16_buf[pos : pos + ln].decode("utf-16-le", "replace")
                if "\x00" in part:
                    part = part.replace("\x00", "")
                safe_parts.append(part)
                pos += ln + 2
            utf8_blob = "\x00".join(safe_parts).encode("utf-8", "replace")
        fold_chunk = DirectFoldChunk(
            child=fn_child,
            parent=fn_parent,
            real=fn_real,
            utf8_blob=utf8_blob,
            ns=fn_ns,
        )

    return (
        start,
        end - start,
        fold_chunk,
        link_targets,
        tags,
        ext_bases,
        ext_attrs,
        size_overflow,
    )


def parse_records_serial(
    blob: bytes | bytearray | memoryview,
    rec_size: int,
    *,
    progress: Progress | None = None,
    cancel: Cancel | None = None,
    bytes_per_sector: int = 0,
    cluster_size: int = 4096,
) -> list[ParsedRecord | None]:
    """单线程顺序解析（小表 / 单线程配置）。

    ``bytes_per_sector > 0`` 时先就地 USA（只读缓冲会先拷到 bytearray）。
    """
    if bytes_per_sector > 0:
        if isinstance(blob, bytes):
            blob = bytearray(blob)
        elif isinstance(blob, memoryview) and blob.readonly:
            blob = bytearray(blob)
    n = len(blob) // rec_size
    own_mv = not isinstance(blob, memoryview)
    mv = memoryview(blob) if own_mv else blob
    try:
        if bytes_per_sector > 0:
            from .volume import apply_usa

            for i in range(n):
                off = i * rec_size
                if off + 4 <= len(mv) and mv[off : off + 4] == b"FILE":
                    apply_usa(mv, bytes_per_sector, start=off, length=rec_size)

        out: list[ParsedRecord | None] = [None] * n
        step = max(1, n // 200) if n else 1
        for i in range(n):
            if i % step == 0:
                if cancel and cancel():
                    raise InterruptedError("cancelled")
                if progress is not None:
                    progress(i, n)
            off = i * rec_size
            if (
                off + 0x18 > len(mv)
                or mv[off : off + 4] != b"FILE"
                or (mv[off + 0x16] & 0x01) == 0
            ):
                continue
            out[i] = parse_record(mv[off : off + rec_size], i, cluster_size)
        if progress is not None:
            progress(n, n)
        return out
    finally:
        if own_mv:
            mv.release()


def begin_parse_pool(
    n_records_hint: int = 0,
    procs: int | None = None,
) -> tuple[ThreadParsePool | None, int]:
    """创建 MFT 并发解析线程池；线程数为 1 时不起池直接返回 ``(None, 1)``。"""
    if procs is None:
        procs = choose_mft_procs(max(n_records_hint, _RECORDS_PER_PROC * 2))
    else:
        procs = max(1, min(_MAX_PROCS, int(procs)))
    if procs <= 1:
        return None, 1
    try:
        return ThreadParsePool(workers=procs), procs
    except Exception:  # noqa: BLE001
        return None, procs


def close_parse_pool(pool: ThreadParsePool | None, *, terminate: bool = False) -> None:
    """关闭由 :func:`begin_parse_pool` 创建的解析线程池。"""
    if pool is None:
        return
    try:
        if terminate:
            pool.terminate()
        else:
            pool.close()
        pool.join()
    except Exception:  # noqa: BLE001
        try:
            pool.terminate()
            pool.join()
        except Exception:  # noqa: BLE001
            pass


def _serial_to_compact(
    blob: bytes | bytearray | memoryview,
    rec_size: int,
    *,
    progress: Progress | None = None,
    cancel: Cancel | None = None,
    bytes_per_sector: int = 0,
    cluster_size: int = 4096,
) -> CompactMftTable:
    """串行解析后压成 CompactMftTable（小表 / 单线程）。"""
    parsed = parse_records_serial(
        blob,
        rec_size,
        progress=progress,
        cancel=cancel,
        bytes_per_sector=bytes_per_sector,
        cluster_size=cluster_size,
    )
    meta, names, link_targets, tags = _pack_chunk(parsed)
    return CompactMftTable(
        n_records=len(parsed),
        meta=meta,
        names=names,
        link_targets=link_targets,
        reparse_tags=tags,
    )


Progress = Callable[[int, int], None]  # (done, total)


Cancel = Callable[[], bool]
