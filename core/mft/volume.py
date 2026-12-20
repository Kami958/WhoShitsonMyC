"""打开卷、读 BPB、按 runlist 流式读取 $MFT 记录。"""

from __future__ import annotations

import ctypes
import os
import struct
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from ctypes import wintypes
from dataclasses import dataclass

# Win32
GENERIC_READ = 0x80000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
FILE_SHARE_DELETE = 0x00000004
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
FILE_BEGIN = 0
# 可选：绕过系统缓存（需对齐）；默认不用，兼容性优先
FILE_FLAG_NO_BUFFERING = 0x20000000
# 打开成异步句柄，读请求走 OVERLAPPED 提交
FILE_FLAG_OVERLAPPED = 0x40000000

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.CreateFileW.restype = wintypes.HANDLE
kernel32.ReadFile.argtypes = [
    wintypes.HANDLE,
    wintypes.LPVOID,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
    wintypes.LPVOID,
]
kernel32.SetFilePointerEx.argtypes = [
    wintypes.HANDLE,
    ctypes.c_int64,
    ctypes.POINTER(ctypes.c_int64),
    wintypes.DWORD,
]
kernel32.CreateEventW.restype = wintypes.HANDLE
kernel32.CreateEventW.argtypes = [
    wintypes.LPVOID,
    wintypes.BOOL,
    wintypes.BOOL,
    wintypes.LPCWSTR,
]
kernel32.WaitForSingleObject.restype = wintypes.DWORD
kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.GetOverlappedResult.restype = wintypes.BOOL
kernel32.GetOverlappedResult.argtypes = [
    wintypes.HANDLE,
    ctypes.c_void_p,
    ctypes.POINTER(wintypes.DWORD),
    wintypes.BOOL,
]
kernel32.CancelIoEx.restype = wintypes.BOOL
kernel32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]


class _OVERLAPPED(ctypes.Structure):
    """OVERLAPPED 结构里异步读写用得上的字段。"""

    _fields_ = [
        ("Internal", ctypes.c_void_p),
        ("InternalHigh", ctypes.c_void_p),
        ("Offset", wintypes.DWORD),
        ("OffsetHigh", wintypes.DWORD),
        ("hEvent", wintypes.HANDLE),
    ]


# 大 run 切段读：固态走异步提交，机械盘走单线程同步
_READ_SEGMENT = 16 * 1024 * 1024  # 16 MiB
_READ_THREADS = 4
_OVERLAPPED_DEPTH = 4  # 同时在飞的异步读请求数，实测 4 已到顶
_IO_TIMEOUT_MS = 120000
_CANCEL_WAIT_MS = 5000
ERROR_IO_PENDING = 997
ERROR_OPERATION_ABORTED = 995

# 等待超时且取消后仍未确认完成的请求。
# 内核可能仍在向它的缓冲写数据，因此这些对象永远不释放；
# 单个请求最大 16MiB，最多泄漏 depth 份，远小于让内核写已释放内存的风险。
_ORPHANS: list[tuple[object, ...]] = []


class MftIoError(OSError):
    """卷打开/读取失败。"""


@dataclass(slots=True)
class BootInfo:
    bytes_per_sector: int
    sectors_per_cluster: int
    cluster_size: int
    mft_lcn: int
    record_size: int  # 通常 1024


@dataclass(frozen=True, slots=True)
class _MftAttributeListEntry:
    """`$ATTRIBUTE_LIST` 中定位一个属性 extent 的条目。"""

    type_code: int
    name: str
    lowest_vcn: int
    record_number: int
    sequence: int
    instance: int


@dataclass(frozen=True, slots=True)
class _NonResidentAttribute:
    """解析 `$MFT` extent 时需要的非驻留属性头字段。"""

    type_code: int
    name: str
    lowest_vcn: int
    highest_vcn: int
    instance: int
    runlist: bytes


def is_ntfs_volume(drive_root: str) -> bool:
    """``drive_root`` 形如 ``C:\\``。"""
    root = drive_root
    if not root.endswith("\\"):
        root = root + "\\"
    fs_name = ctypes.create_unicode_buffer(32)
    ok = kernel32.GetVolumeInformationW(
        root,
        None,
        0,
        None,
        None,
        None,
        fs_name,
        32,
    )
    return bool(ok) and fs_name.value.upper() == "NTFS"


def open_volume(
    drive_letter: str, *, no_buffering: bool = False, overlapped: bool = False
) -> wintypes.HANDLE:
    """打开 ``\\\\.\\C:``。需要管理员权限才能读 MFT。

    ``overlapped=True`` 打开成异步句柄，供 OVERLAPPED 提交并发读。
    """
    path = f"\\\\.\\{drive_letter}:"
    flags = FILE_FLAG_NO_BUFFERING if no_buffering else 0
    if overlapped:
        flags |= FILE_FLAG_OVERLAPPED
    handle = kernel32.CreateFileW(
        path,
        GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        None,
        OPEN_EXISTING,
        flags,
        None,
    )
    if handle == INVALID_HANDLE_VALUE or handle is None:
        err = ctypes.get_last_error()
        raise MftIoError(f"CreateFileW({path}) failed, winerr={err}")
    return handle


def _handle_is_parked(handle: object) -> bool:
    """句柄是否已被 ``_ORPHANS`` 接管。被接管时内核可能仍在使用它。"""
    target = int(handle or 0)
    if not target:
        return False
    return any(int(item[0] or 0) == target for item in _ORPHANS)


def close_handle(handle: wintypes.HANDLE) -> None:
    if handle and handle != INVALID_HANDLE_VALUE:
        if _handle_is_parked(handle):
            # 有请求没确认完成，句柄与私有缓冲都不能回收，宁可留到进程退出
            return
        kernel32.CloseHandle(handle)


def _seek(handle: wintypes.HANDLE, offset: int) -> None:
    new_pos = ctypes.c_int64(0)
    ok = kernel32.SetFilePointerEx(
        handle, ctypes.c_int64(offset), ctypes.byref(new_pos), FILE_BEGIN
    )
    if not ok:
        raise MftIoError(f"SetFilePointerEx({offset}) failed")


def _read_exact_into(
    handle: wintypes.HANDLE,
    dest: bytearray | memoryview,
    dest_off: int,
    size: int,
) -> None:
    """把 ``size`` 字节读入 ``dest[dest_off:dest_off+size]``，零额外 ``bytes`` 拷贝。"""
    if size <= 0:
        return
    if dest_off < 0 or dest_off + size > len(dest):
        raise MftIoError("read destination out of range")
    # from_buffer 直接指向目标；ReadFile 落地即就位
    if isinstance(dest, memoryview):
        # memoryview 需可写 contiguous
        raw = dest[dest_off : dest_off + size]
        buf = (ctypes.c_char * size).from_buffer(raw)
    else:
        buf = (ctypes.c_char * size).from_buffer(dest, dest_off)
    done = 0
    while done < size:
        n = wintypes.DWORD(0)
        ok = kernel32.ReadFile(
            handle,
            ctypes.byref(buf, done),
            size - done,
            ctypes.byref(n),
            None,
        )
        if not ok or n.value == 0:
            err = ctypes.get_last_error()
            raise MftIoError(f"ReadFile failed at +{done}, winerr={err}")
        done += n.value


def _read_exact(handle: wintypes.HANDLE, size: int) -> bytes:
    buf = bytearray(size)
    _read_exact_into(handle, buf, 0, size)
    return bytes(buf)


def read_at(handle: wintypes.HANDLE, offset: int, size: int) -> bytes:
    _seek(handle, offset)
    return _read_exact(handle, size)


def read_at_into(
    handle: wintypes.HANDLE,
    offset: int,
    dest: bytearray | memoryview,
    dest_off: int,
    size: int,
) -> None:
    """读 ``offset`` 处 ``size`` 字节写入 ``dest[dest_off:]``。"""
    _seek(handle, offset)
    _read_exact_into(handle, dest, dest_off, size)


def parse_boot(boot: bytes) -> BootInfo:
    if len(boot) < 0x50:
        raise MftIoError("boot sector too short")
    # OEM ID "NTFS    " at 0x03
    oem = boot[3:11]
    if oem != b"NTFS    ":
        raise MftIoError(f"not NTFS boot (oem={oem!r})")
    bps = struct.unpack_from("<H", boot, 0x0B)[0]
    spc = boot[0x0D]
    if bps == 0 or spc == 0:
        raise MftIoError("invalid BPB")
    mft_lcn = struct.unpack_from("<q", boot, 0x30)[0]
    raw_cps = struct.unpack_from("<b", boot, 0x40)[0]
    if raw_cps < 0:
        record_size = 1 << (-raw_cps)
    else:
        record_size = raw_cps * spc * bps
    if record_size < 512 or record_size > 65536:
        # 损坏或恶意引导扇区可能算出天文数字，不拦住会直接吃满内存。
        # 上限取 NTFS 最大簇大小：大簇卷的记录尺寸可以等于簇大小。
        raise MftIoError(f"bad record size raw={raw_cps}")
    return BootInfo(
        bytes_per_sector=bps,
        sectors_per_cluster=spc,
        cluster_size=bps * spc,
        mft_lcn=mft_lcn,
        record_size=record_size,
    )


def decode_runlist(data: bytes, cluster_size: int) -> list[tuple[int, int]]:
    """解码 non-resident runlist → ``[(lcn, byte_length), ...]``（稀疏 lcn=-1）。"""
    runs: list[tuple[int, int]] = []
    i = 0
    prev_lcn = 0
    n = len(data)
    while i < n:
        header = data[i]
        i += 1
        if header == 0:
            break
        len_size = header & 0x0F
        off_size = header >> 4
        if len_size == 0 or i + len_size + off_size > n:
            break
        run_len = int.from_bytes(data[i : i + len_size], "little")
        i += len_size
        if off_size == 0:
            # 稀疏
            runs.append((-1, run_len * cluster_size))
            continue
        off_bytes = data[i : i + off_size]
        i += off_size
        # 有符号 little-endian
        off = int.from_bytes(off_bytes, "little", signed=True)
        prev_lcn = prev_lcn + off
        runs.append((prev_lcn, run_len * cluster_size))
    return runs


def _decode_runlist_strict(data: bytes, cluster_size: int) -> list[tuple[int, int]]:
    """严格解码一个 mapping-pairs 数组，元数据损坏时抛出 ``MftIoError``。"""
    if cluster_size <= 0:
        raise MftIoError("invalid cluster size in runlist")
    runs: list[tuple[int, int]] = []
    i = 0
    prev_lcn = 0
    terminated = False
    while i < len(data):
        header = data[i]
        i += 1
        if header == 0:
            terminated = True
            break
        len_size = header & 0x0F
        off_size = header >> 4
        if len_size == 0 or len_size > 8 or off_size > 8:
            raise MftIoError("invalid MFT runlist header")
        if i + len_size + off_size > len(data):
            raise MftIoError("truncated MFT runlist")
        run_len = int.from_bytes(data[i : i + len_size], "little")
        i += len_size
        if run_len <= 0:
            raise MftIoError("invalid MFT runlist length")
        if off_size == 0:
            lcn = -1
        else:
            off = int.from_bytes(data[i : i + off_size], "little", signed=True)
            i += off_size
            prev_lcn += off
            if prev_lcn < 0:
                raise MftIoError("invalid MFT runlist LCN")
            lcn = prev_lcn
        runs.append((lcn, run_len * cluster_size))
    if not terminated or not runs:
        raise MftIoError("MFT runlist terminator or data missing")
    return runs


def apply_usa(
    record: bytearray | memoryview,
    bytes_per_sector: int,
    *,
    start: int = 0,
    length: int | None = None,
) -> None:
    """应用 Update Sequence Array，修复各扇区末尾。

    ``start``/``length`` 可对大块缓冲中的单条记录就地修复；
    支持 ``bytearray`` 与可写 ``memoryview``（含 SharedMemory）。
    """
    n = len(record) if length is None else length
    if n < 8 or start < 0 or start + n > len(record):
        return
    usa_off = struct.unpack_from("<H", record, start + 0x04)[0]
    usa_count = struct.unpack_from("<H", record, start + 0x06)[0]
    if usa_off == 0 or usa_count < 2:
        return
    usa_end = usa_off + usa_count * 2
    if usa_end > n:
        return
    # usa[0] = USN；usa[1..] = 各扇区末尾原始字
    for s in range(usa_count - 1):
        sector_end = (s + 1) * bytes_per_sector
        if sector_end > n:
            break
        src = start + usa_off + 2 + s * 2
        dst = start + sector_end - 2
        record[dst : dst + 2] = record[src : src + 2]


def _find_nonresident_data_runs(record: bytes, cluster_size: int) -> list[tuple[int, int]] | None:
    """从 $MFT 基记录里取出未命名 $DATA 的 runlist。"""
    from .parse import iter_attributes  # 局部导入避免环

    for attr in iter_attributes(record):
        if attr.type_code != 0x80:  # DATA
            continue
        if attr.name:
            continue  # 只要默认数据流
        if attr.non_resident and attr.runlist is not None:
            return decode_runlist(attr.runlist, cluster_size)
    return None


def _parse_attribute_list_entries(data: bytes) -> list[_MftAttributeListEntry]:
    """解析 `$ATTRIBUTE_LIST` 值中的 8 字节对齐条目。"""
    entries: list[_MftAttributeListEntry] = []
    off = 0
    n = len(data)
    while off < n:
        # 驻留属性值通常会带尾部零填充。属性列表本身没有终止条目，
        # 只有剩余区域全为零时才能把它视作填充。
        if data[off] == 0 and not any(data[off:]):
            break
        if off + 0x1A > n:
            raise MftIoError("truncated ATTRIBUTE_LIST entry")
        type_code = struct.unpack_from("<I", data, off)[0]
        entry_len = struct.unpack_from("<H", data, off + 0x04)[0]
        name_len = data[off + 0x06]
        name_off = data[off + 0x07]
        if (
            entry_len < 0x1A
            or entry_len % 8
            or off + entry_len > n
            or type_code in (0, 0xFFFFFFFF)
        ):
            raise MftIoError("invalid ATTRIBUTE_LIST entry")
        if name_len:
            name_end = name_off + name_len * 2
            if name_off < 0x1A or name_end > entry_len:
                raise MftIoError("invalid ATTRIBUTE_LIST entry name")
            try:
                name = data[off + name_off : off + name_end].decode("utf-16-le")
            except UnicodeDecodeError as exc:
                raise MftIoError("invalid ATTRIBUTE_LIST entry name") from exc
        else:
            name = ""
        lowest_vcn = struct.unpack_from("<q", data, off + 0x08)[0]
        if lowest_vcn < 0:
            raise MftIoError("invalid ATTRIBUTE_LIST lowest VCN")
        reference = struct.unpack_from("<Q", data, off + 0x10)[0]
        entries.append(
            _MftAttributeListEntry(
                type_code=type_code,
                name=name,
                lowest_vcn=lowest_vcn,
                record_number=reference & 0x0000FFFFFFFFFFFF,
                sequence=(reference >> 48) & 0xFFFF,
                instance=struct.unpack_from("<H", data, off + 0x18)[0],
            )
        )
        off += entry_len
    if not entries:
        raise MftIoError("empty ATTRIBUTE_LIST")
    return entries


def _iter_nonresident_attributes(record: bytes):
    """按原始属性头读取非驻留属性的 extent 元数据。"""
    mv = memoryview(record)
    n = len(mv)
    if n < 0x18 or mv[0:4] != b"FILE":
        raise MftIoError("invalid MFT extension record")
    off = struct.unpack_from("<H", mv, 0x14)[0]
    while off + 8 <= n:
        type_code = struct.unpack_from("<I", mv, off)[0]
        if type_code == 0xFFFFFFFF:
            return
        attr_len = struct.unpack_from("<I", mv, off + 0x04)[0]
        if attr_len < 8 or off + attr_len > n:
            raise MftIoError("invalid MFT attribute length")
        non_resident = mv[off + 0x08]
        if non_resident:
            if attr_len < 0x40:
                raise MftIoError("invalid non-resident MFT attribute")
            name_len = mv[off + 0x09]
            name_off = struct.unpack_from("<H", mv, off + 0x0A)[0]
            if name_len:
                name_end = name_off + name_len * 2
                if name_off < 0x40 or name_end > attr_len:
                    raise MftIoError("invalid MFT attribute name")
                try:
                    name = bytes(
                        mv[off + name_off : off + name_end]
                    ).decode("utf-16-le")
                except UnicodeDecodeError as exc:
                    raise MftIoError("invalid MFT attribute name") from exc
            else:
                name = ""
            run_off = struct.unpack_from("<H", mv, off + 0x20)[0]
            if run_off < 0x40 or run_off >= attr_len:
                raise MftIoError("invalid MFT mapping-pairs offset")
            yield _NonResidentAttribute(
                type_code=type_code,
                name=name,
                lowest_vcn=struct.unpack_from("<q", mv, off + 0x10)[0],
                highest_vcn=struct.unpack_from("<q", mv, off + 0x18)[0],
                instance=struct.unpack_from("<H", mv, off + 0x0E)[0],
                runlist=bytes(mv[off + run_off : off + attr_len]),
            )
        off += attr_len
    raise MftIoError("MFT attribute terminator missing")


def _read_runlist_value(
    handle: wintypes.HANDLE,
    boot: BootInfo,
    runs: list[tuple[int, int]],
    size: int,
) -> bytes:
    """按 runlist 读取一个非驻留属性值，稀疏段保持为零。"""
    if size < 0:
        raise MftIoError("invalid non-resident attribute size")
    if size == 0:
        return b""
    value = bytearray(size)
    value_off = 0
    bps = max(1, boot.bytes_per_sector)
    for lcn, length in runs:
        if value_off >= size:
            break
        if length <= 0:
            raise MftIoError("invalid non-resident attribute run length")
        take = min(length, size - value_off)
        if lcn >= 0:
            read_len = ((take + bps - 1) // bps) * bps
            if read_len > length:
                read_len = length
            if read_len < take:
                raise MftIoError("non-resident attribute run is too short")
            raw = read_at(handle, lcn * boot.cluster_size, read_len)
            if len(raw) < take:
                raise MftIoError("short non-resident attribute read")
            value[value_off : value_off + take] = raw[:take]
        value_off += take
    if value_off < size:
        raise MftIoError("non-resident attribute runlist is too short")
    return bytes(value)


def _read_mft_stream_range(
    handle: wintypes.HANDLE,
    boot: BootInfo,
    runs: list[tuple[int, int]],
    stream_offset: int,
    size: int,
) -> bytes:
    """从已知的 MFT stream 前段读取一个逻辑范围。"""
    if stream_offset < 0 or size <= 0:
        raise MftIoError("invalid MFT stream range")
    out = bytearray(size)
    logical_pos = stream_offset
    out_off = 0
    remaining = size
    for lcn, length in runs:
        if length <= 0:
            continue
        if logical_pos >= length:
            logical_pos -= length
            continue
        take = min(remaining, length - logical_pos)
        if lcn < 0:
            raise MftIoError("MFT extension record is in a sparse run")
        raw = read_at(
            handle,
            lcn * boot.cluster_size + logical_pos,
            take,
        )
        if len(raw) != take:
            raise MftIoError("short MFT extension record read")
        out[out_off : out_off + take] = raw
        out_off += take
        remaining -= take
        logical_pos = 0
        if remaining == 0:
            return bytes(out)
    raise MftIoError("MFT extension record is outside the known runlist")


def _read_mft_extension_record(
    handle: wintypes.HANDLE,
    boot: BootInfo,
    bootstrap_runs: list[tuple[int, int]],
    record_number: int,
    sequence: int,
) -> bytes:
    """读取属性列表引用的扩展记录并校验记录身份。"""
    if record_number < 0:
        raise MftIoError("invalid MFT extension record number")
    try:
        record = bytearray(
            _read_mft_stream_range(
                handle,
                boot,
                bootstrap_runs,
                record_number * boot.record_size,
                boot.record_size,
            )
        )
    except MftIoError as exc:
        raise MftIoError(
            f"cannot read MFT extension record #{record_number}"
        ) from exc
    apply_usa(record, boot.bytes_per_sector)
    if record[0:4] != b"FILE":
        raise MftIoError(f"MFT extension record #{record_number} is not FILE")
    actual_number = struct.unpack_from("<I", record, 0x2C)[0]
    if actual_number != record_number:
        raise MftIoError(
            f"MFT extension record number mismatch: wanted {record_number}, "
            f"got {actual_number}"
        )
    if sequence and struct.unpack_from("<H", record, 0x10)[0] != sequence:
        raise MftIoError(f"MFT extension record #{record_number} sequence mismatch")
    if not (struct.unpack_from("<H", record, 0x16)[0] & 0x0001):
        raise MftIoError(f"MFT extension record #{record_number} is not in use")
    return bytes(record)


def _find_mft_data_extent(
    record: bytes,
    entry: _MftAttributeListEntry,
    cluster_size: int,
) -> list[tuple[int, int]]:
    """从属性列表指定的记录中取出一个 `$MFT` `$DATA` extent。"""
    for attr in _iter_nonresident_attributes(record):
        if attr.type_code != 0x80 or attr.name:
            continue
        if attr.lowest_vcn != entry.lowest_vcn:
            continue
        if entry.lowest_vcn == 0 and entry.instance and attr.instance != entry.instance:
            continue
        runs = _decode_runlist_strict(attr.runlist, cluster_size)
        cluster_count = 0
        for _lcn, length in runs:
            if length % cluster_size:
                raise MftIoError("MFT runlist is not cluster aligned")
            cluster_count += length // cluster_size
        if cluster_count <= 0:
            raise MftIoError("empty MFT data extent")
        expected_highest = entry.lowest_vcn + cluster_count - 1
        if attr.highest_vcn != expected_highest:
            raise MftIoError("MFT data extent VCN range mismatch")
        return runs
    raise MftIoError(
        f"MFT DATA extent at VCN {entry.lowest_vcn} not found"
    )


def _read_attribute_list_value(
    handle: wintypes.HANDLE, boot: BootInfo, record: bytes
) -> bytes | None:
    """读取记录中的未命名 `$ATTRIBUTE_LIST` 值。"""
    from .parse import iter_attributes

    for attr in iter_attributes(record):
        if attr.type_code != 0x20 or attr.name:
            continue
        if not attr.non_resident:
            if attr.content is None:
                raise MftIoError("$MFT ATTRIBUTE_LIST value not found")
            return bytes(attr.content)
        if not attr.runlist:
            raise MftIoError("$MFT ATTRIBUTE_LIST runlist not found")
        runs = _decode_runlist_strict(attr.runlist, boot.cluster_size)
        return _read_runlist_value(handle, boot, runs, attr.real_size)
    return None


def _resolve_mft_runs_with_attribute_list(
    handle: wintypes.HANDLE, boot: BootInfo, record0: bytes
) -> list[tuple[int, int]] | None:
    """解析记录 0 的 `$ATTRIBUTE_LIST`，合并完整 `$MFT` `$DATA` runlist。"""
    list_value = _read_attribute_list_value(handle, boot, record0)
    if list_value is None:
        return _find_nonresident_data_runs(record0, boot.cluster_size)

    entries = [
        entry
        for entry in _parse_attribute_list_entries(list_value)
        if entry.type_code == 0x80 and not entry.name
    ]
    if not entries:
        raise MftIoError("$MFT DATA entries missing from ATTRIBUTE_LIST")
    entries.sort(key=lambda entry: entry.lowest_vcn)
    if entries[0].lowest_vcn != 0 or entries[0].record_number != 0:
        raise MftIoError("$MFT ATTRIBUTE_LIST has no base DATA extent")
    if any(
        left.lowest_vcn == right.lowest_vcn
        for left, right in zip(entries, entries[1:])
    ):
        raise MftIoError("duplicate MFT DATA extent VCN")

    bootstrap_runs = _find_mft_data_extent(record0, entries[0], boot.cluster_size)
    merged: list[tuple[int, int]] = []
    next_vcn = 0
    for entry in entries:
        if entry.lowest_vcn != next_vcn:
            raise MftIoError(
                f"MFT DATA extent VCN gap at {next_vcn}, "
                f"got {entry.lowest_vcn}"
            )
        if entry.record_number == 0:
            extent_record = record0
        else:
            extent_record = _read_mft_extension_record(
                handle,
                boot,
                bootstrap_runs,
                entry.record_number,
                entry.sequence,
            )
        extent_runs = _find_mft_data_extent(
            extent_record, entry, boot.cluster_size
        )
        merged.extend(extent_runs)
        next_vcn += sum(length // boot.cluster_size for _lcn, length in extent_runs)
    return merged


def _plan_read_jobs(
    runs: list[tuple[int, int]],
    cluster_size: int,
    *,
    segment: int = _READ_SEGMENT,
) -> list[tuple[int, int, int]]:
    """展开为 ``(blob_off, disk_off, length)`` 任务列表（稀疏不进表）。"""
    jobs: list[tuple[int, int, int]] = []
    blob_off = 0
    for lcn, length in runs:
        if length <= 0:
            continue
        if lcn < 0:
            blob_off += length
            continue
        disk_base = lcn * cluster_size
        remaining = length
        local = 0
        while remaining > 0:
            chunk = min(segment, remaining)
            jobs.append((blob_off + local, disk_base + local, chunk))
            local += chunk
            remaining -= chunk
        blob_off += length
    return jobs


def _split_jobs_contiguous(
    jobs: list[tuple[int, int, int]], n_threads: int
) -> list[list[tuple[int, int, int]]]:
    """按 blob 偏移连续切段分给各线程（每线程一条顺序流，利于预取）。

    旧 round-robin 会让单线程在 0/64/128MiB 间跳，HDD/预取不友好。
    """
    if n_threads <= 1 or len(jobs) <= 1:
        return [jobs]
    n_threads = min(n_threads, len(jobs))
    # 按总字节均分，边界落在 job 边界上
    total = sum(ln for _bo, _do, ln in jobs)
    target = max(1, total // n_threads)
    batches: list[list[tuple[int, int, int]]] = []
    cur: list[tuple[int, int, int]] = []
    acc = 0
    for job in jobs:
        cur.append(job)
        acc += job[2]
        if len(batches) < n_threads - 1 and acc >= target:
            batches.append(cur)
            cur = []
            acc = 0
    if cur:
        batches.append(cur)
    return batches


def _read_jobs_concurrent(
    drive_letter: str,
    dest: bytearray | memoryview,
    jobs: list[tuple[int, int, int]],
    *,
    on_bytes: Callable[[int, int], None] | None = None,
    on_range: Callable[[int, int], None] | None = None,
    cancel: Callable[[], bool] | None = None,
    total_est: int = 0,
    threads: int = _READ_THREADS,
) -> None:
    """多句柄并发把 jobs 读进 ``dest``（bytearray 或可写 memoryview）。

    ``on_range(blob_off, length)`` 在每段读完后回调（可读线程触发），
    供 pipeline 按就绪区段派发解析。
    """
    if not jobs:
        return
    n_threads = max(1, min(threads, len(jobs)))
    lock = threading.Lock()
    done_bytes = [0]
    err_box: list[BaseException] = []

    def worker(batch: list[tuple[int, int, int]]) -> None:
        if err_box:
            return
        h = None
        try:
            h = open_volume(drive_letter)
            for blob_off, disk_off, length in batch:
                if err_box:
                    return
                if cancel and cancel():
                    raise MftIoError("cancelled")
                read_at_into(h, disk_off, dest, blob_off, length)
                if on_range is not None:
                    on_range(blob_off, length)
                if on_bytes is not None:
                    with lock:
                        # 用已完成区段的目标偏移上界，稀疏表也能走到 100%
                        done_bytes[0] = max(
                            done_bytes[0], min(blob_off + length, total_est)
                        )
                        on_bytes(done_bytes[0], total_est)
        except BaseException as exc:  # noqa: BLE001
            with lock:
                if not err_box:
                    err_box.append(exc)
        finally:
            if h is not None:
                close_handle(h)

    batches = _split_jobs_contiguous(jobs, n_threads)

    if len(batches) == 1:
        worker(batches[0])
    else:
        with ThreadPoolExecutor(max_workers=len(batches)) as ex:
            futs = [ex.submit(worker, b) for b in batches if b]
            for f in as_completed(futs):
                f.result()  # 传播线程内未捕获异常
    if err_box:
        raise err_box[0]


def prefer_overlapped_read(drive_letter: str | None) -> bool:
    """是否用异步提交的方式读 $MFT。

    异步读单独测时比同步快三成，但完整扫描里读与写库共用同一块盘，
    压满请求队列会挤占写入带宽，实测总时长持平甚至略慢。因此默认
    关闭，置 WSMC_OVERLAPPED=1 开启，供读盘是唯一瓶颈的机器验证。
    机械盘、判断不出或非 Windows 一律返回 False。
    """
    if not drive_letter or not os.environ.get("WSMC_OVERLAPPED"):
        return False
    if os.environ.get("WSMC_NO_OVERLAPPED"):
        return False
    try:
        from ..store import is_rotational_drive
    except Exception:  # noqa: BLE001
        return False
    try:
        return is_rotational_drive(drive_letter) is False
    except Exception:  # noqa: BLE001
        return False


def _submit_overlapped(
    handle: wintypes.HANDLE,
    offset: int,
    size: int,
) -> tuple[_OVERLAPPED, object, int]:
    """提交一次异步读，数据先落在私有缓冲，完成后再拷到目标。

    不直接写共享内存：超时后内核仍可能写这块缓冲，私有缓冲被
    ``_ORPHANS`` 接管就不会出现内核写已释放内存。
    """
    ov = _OVERLAPPED()
    ov.Offset = offset & 0xFFFFFFFF
    ov.OffsetHigh = (offset >> 32) & 0xFFFFFFFF
    ov.hEvent = kernel32.CreateEventW(None, True, False, None)
    if not ov.hEvent:
        raise MftIoError("CreateEventW failed")
    buf = (ctypes.c_char * size)()
    got = wintypes.DWORD(0)
    ok = kernel32.ReadFile(
        handle, buf, size, ctypes.byref(got), ctypes.byref(ov)
    )
    if not ok:
        err = ctypes.get_last_error()
        if err != ERROR_IO_PENDING:
            kernel32.CloseHandle(ov.hEvent)
            raise MftIoError(f"ReadFile failed at +{offset}, winerr={err}")
    return ov, buf, size


def _wait_overlapped(
    handle: wintypes.HANDLE, ov: _OVERLAPPED, buf: object, size: int
) -> None:
    """等待一个异步读完成并校验收到的字节数。

    超时先尝试取消；取消后仍无法确认完成的，把请求交给 ``_ORPHANS``
    并报错，由调用方放弃关闭句柄与释放缓冲，不再冒险。
    """
    rc = kernel32.WaitForSingleObject(ov.hEvent, _IO_TIMEOUT_MS)
    if rc != 0:
        kernel32.CancelIoEx(handle, ctypes.byref(ov))
        rc = kernel32.WaitForSingleObject(ov.hEvent, _CANCEL_WAIT_MS)
        if rc != 0:
            _ORPHANS.append((handle, ov, buf))
            raise MftIoError(
                f"overlapped read did not finish, rc={rc}; request parked"
            )
    got = wintypes.DWORD(0)
    ok = kernel32.GetOverlappedResult(
        handle, ctypes.byref(ov), ctypes.byref(got), False
    )
    # 错误码必须在 CloseHandle 之前取，否则会被它覆盖成 0
    err = ctypes.get_last_error() if not ok else 0
    kernel32.CloseHandle(ov.hEvent)
    if not ok:
        if err == ERROR_OPERATION_ABORTED:
            raise MftIoError("cancelled")
        raise MftIoError(f"overlapped read failed, winerr={err}")
    if got.value != size:
        raise MftIoError(f"overlapped read short: got={got.value} want={size}")


def _copy_out(
    dest: bytearray | memoryview, dest_off: int, buf: object, size: int
) -> None:
    """把私有缓冲拷进目标，目标可能是 ``SharedMemory`` 的视图。"""
    if isinstance(dest, memoryview):
        raw = dest[dest_off : dest_off + size]
        target = (ctypes.c_char * size).from_buffer(raw)
    else:
        target = (ctypes.c_char * size).from_buffer(dest, dest_off)
    ctypes.memmove(target, buf, size)


def _complete_head(
    handle: wintypes.HANDLE,
    pending: list[tuple[_OVERLAPPED, object, int, int, int]],
    dest: bytearray | memoryview,
    dest_base: int,
    on_segment: Callable[[int, int], None] | None,
) -> None:
    """等队首完成、写回目标、再出队。

    失败时先出队再抛：该请求已经终结，事件句柄被关闭或请求被挂进
    ``_ORPHANS``，留在队列里会让收尾逻辑对它再等一次。
    """
    ov, buf, size, blob_off, _disk = pending[0]
    try:
        _wait_overlapped(handle, ov, buf, size)
        _copy_out(dest, dest_base + blob_off, buf, size)
    except BaseException:
        pending.pop(0)
        raise
    pending.pop(0)
    if on_segment is not None:
        on_segment(blob_off, size)


def _drain_overlapped(
    handle: wintypes.HANDLE,
    pending: list[tuple[_OVERLAPPED, object, int, int, int]],
) -> None:
    """异常时先取消在飞请求，再逐个等掉。确认不了的交给 ``_ORPHANS``。"""
    for item in pending:
        kernel32.CancelIoEx(handle, ctypes.byref(item[0]))
    while pending:
        ov, buf, size = pending[0][0], pending[0][1], pending[0][2]
        try:
            _wait_overlapped(handle, ov, buf, size)
        except Exception as exc:  # noqa: BLE001
            # 取消后正常会报 ABORTED，超时的已由 _wait_overlapped 挂进 _ORPHANS；
            # 这里只记录，不再二次等待已经终结的请求
            if "cancelled" not in str(exc):
                try:
                    from ..applog import warn as _log_warn

                    _log_warn(
                        f"overlapped drain failed | reason={type(exc).__name__}: {exc}"
                    )
                except Exception:  # noqa: BLE001
                    pass
        pending.pop(0)


def read_segments_overlapped(
    handle: wintypes.HANDLE,
    segments: list[tuple[int, int, int]],
    dest: bytearray | memoryview,
    dest_base: int = 0,
    *,
    depth: int = _OVERLAPPED_DEPTH,
    on_segment: Callable[[int, int], None] | None = None,
    cancel: Callable[[], bool] | None = None,
) -> None:
    """把 ``segments`` 提交为异步读，最多 ``depth`` 个同时在飞。

    ``segments`` 为 ``(目标内偏移, 磁盘偏移, 长度)``，目标写入
    ``dest[dest_base + 目标内偏移]``。每段先读进私有缓冲，完成后才拷进
    目标，所以中途失败不会在共享内存里留下写了一半的数据。
    ``on_segment`` 按提交顺序回调，与逐段同步读的顺序一致。
    """
    if not segments:
        return
    limit = max(1, int(depth))
    pending: list[tuple[_OVERLAPPED, object, int, int, int]] = []
    try:
        for blob_off, disk_off, length in segments:
            if length <= 0:
                continue
            if cancel and cancel():
                raise MftIoError("cancelled")
            while len(pending) >= limit:
                _complete_head(handle, pending, dest, dest_base, on_segment)
            ov, buf, size = _submit_overlapped(handle, disk_off, length)
            pending.append((ov, buf, size, blob_off, disk_off))
        while pending:
            _complete_head(handle, pending, dest, dest_base, on_segment)
    except BaseException:
        _drain_overlapped(handle, pending)
        raise


def _read_mft_bitmap_from_record0(
    handle: wintypes.HANDLE,
    boot: BootInfo,
    record0: bytes,
    n_records: int,
) -> bytes | None:
    """从 $MFT 基记录读取 $BITMAP（0xB0）属性；缺失或异常时返回 None。"""
    if n_records <= 0 or os.environ.get("WSMC_NO_MFT_BITMAP"):
        return None
    from .parse import iter_attributes

    want_bytes = (n_records + 7) // 8
    try:
        for attr in iter_attributes(record0):
            if attr.type_code != 0xB0 or attr.name:
                continue
            if not attr.non_resident:
                if attr.content is not None:
                    return bytes(attr.content[:want_bytes])
                return None
            if not attr.runlist:
                return None
            if attr.real_size > 0:
                want_bytes = min(want_bytes, attr.real_size)
            bmp_runs = decode_runlist(attr.runlist, boot.cluster_size)
            if not bmp_runs:
                return None
            buf = bytearray()
            remaining = want_bytes
            for lcn, length in bmp_runs:
                if remaining <= 0:
                    break
                take = min(length, remaining)
                if take <= 0:
                    continue
                if lcn < 0:
                    buf.extend(bytes(take))
                else:
                    # 读盘按扇区对齐，再截断到所需字节数
                    bps = max(512, boot.bytes_per_sector)
                    aligned = ((take + bps - 1) // bps) * bps
                    aligned = min(aligned, length)
                    raw = read_at(handle, lcn * boot.cluster_size, aligned)
                    buf.extend(raw[:take])
                remaining -= take
            return bytes(buf) if buf else None
    except Exception:  # noqa: BLE001 - 位图不可读时无缝回退全表读
        return None
    return None


def filter_jobs_by_bitmap(
    jobs: list[tuple[int, int, int]],
    bitmap: bytes | None,
    rec_size: int,
    *,
    min_skip_bytes: int = 16 * 1024 * 1024,
) -> list[tuple[int, int, int]]:
    """借助 $MFT $BITMAP 跳过大段连续空闲记录区段，减少无效读盘 IO。

    只裁掉宽度不少于 ``min_skip_bytes`` 且按 8 条记录对齐的全零区段，
    同时保留首段系统元数据（前 1 MiB 永不跳过），位图未覆盖的尾部也保守保留。
    """
    if not jobs or not bitmap or rec_size <= 0:
        return jobs
    # 按 1 MiB（128 字节位图 = 1024 条记录）对齐网格扫描，仅在连续全零宽度达到
    # min_skip_bytes 时才跳过，既不被碎片边界错位废掉，也不切碎顺序预读流。
    unit_bmp_bytes = max(1, (1024 * 1024) // (rec_size * 8))
    unit_bytes = unit_bmp_bytes * 8 * rec_size
    min_skip = max(unit_bytes, int(min_skip_bytes))
    bmp_len = len(bitmap)
    out: list[tuple[int, int, int]] = []

    for blob_off, disk_off, length in jobs:
        if length < min_skip:
            out.append((blob_off, disk_off, length))
            continue
        job_end = blob_off + length
        cur_keep_lo = blob_off
        pos = ((blob_off + unit_bytes - 1) // unit_bytes) * unit_bytes
        while pos + unit_bytes <= job_end:
            blk_idx = pos // unit_bytes
            if blk_idx == 0:
                pos += unit_bytes
                continue
            b_lo = blk_idx * unit_bmp_bytes
            b_hi = b_lo + unit_bmp_bytes
            if b_hi > bmp_len:
                break
            if not any(bitmap[b_lo:b_hi]):
                zero_start = pos
                pos += unit_bytes
                while pos + unit_bytes <= job_end:
                    nxt_idx = pos // unit_bytes
                    nb_lo = nxt_idx * unit_bmp_bytes
                    nb_hi = nb_lo + unit_bmp_bytes
                    if nb_hi > bmp_len or any(bitmap[nb_lo:nb_hi]):
                        break
                    pos += unit_bytes
                if pos - zero_start >= min_skip:
                    if zero_start > cur_keep_lo:
                        out.append(
                            (
                                cur_keep_lo,
                                disk_off + (cur_keep_lo - blob_off),
                                zero_start - cur_keep_lo,
                            )
                        )
                    cur_keep_lo = pos
            else:
                pos += unit_bytes
        if job_end > cur_keep_lo:
            out.append(
                (cur_keep_lo, disk_off + (cur_keep_lo - blob_off), job_end - cur_keep_lo)
            )
    return out


def resolve_mft_layout_with_bitmap(
    handle: wintypes.HANDLE, boot: BootInfo
) -> tuple[list[tuple[int, int]], int, int, bytes | None]:
    """读 $MFT 基记录 → ``(runs, usable_bytes, record_size, bitmap)``。"""
    rec_size = boot.record_size
    mft_offset = boot.mft_lcn * boot.cluster_size
    first = bytearray(rec_size)
    read_at_into(handle, mft_offset, first, 0, rec_size)
    apply_usa(first, boot.bytes_per_sector)
    if first[0:4] != b"FILE":
        raise MftIoError("MFT record 0 magic is not FILE")
    rec0_bytes = bytes(first)
    runs = _resolve_mft_runs_with_attribute_list(handle, boot, rec0_bytes)
    if not runs:
        raise MftIoError("$MFT DATA runlist not found")
    total_est = sum(length for _lcn, length in runs if length > 0)
    usable = (total_est // rec_size) * rec_size
    n_records = usable // rec_size if rec_size else 0
    bitmap = _read_mft_bitmap_from_record0(handle, boot, rec0_bytes, n_records)
    return runs, usable, rec_size, bitmap


def resolve_mft_layout(
    handle: wintypes.HANDLE, boot: BootInfo
) -> tuple[list[tuple[int, int]], int, int]:
    """读 $MFT 基记录 → ``(runs, usable_bytes, record_size)``。

    ``usable_bytes`` 已按整记录对齐，供 SharedMemory / bytearray 定长分配。
    """
    runs, usable, rec_size, _bmp = resolve_mft_layout_with_bitmap(handle, boot)
    return runs, usable, rec_size


def fill_mft_buffer(
    handle: wintypes.HANDLE,
    boot: BootInfo,
    dest: bytearray | memoryview,
    *,
    runs: list[tuple[int, int]] | None = None,
    usable: int | None = None,
    on_bytes: Callable[[int, int], None] | None = None,
    on_range: Callable[[int, int], None] | None = None,
    cancel: Callable[[], bool] | None = None,
    drive_letter: str | None = None,
    threads: int | None = None,
    apply_usa_now: bool = True,
) -> int:
    """把 $MFT 填进已有缓冲 ``dest``（须 ≥ 表长），返回 ``record_size``。

    供 pipeline 直接写入 SharedMemory，避免「bytearray → shm」二次拷贝。
    ``apply_usa_now=False`` 时留给 worker 分片就地 USA（与解析重叠）。
    ``on_range(blob_off, length)``：每段物理读完成后回调，用于读∥解析流水。

    默认走多线程同步读，机械盘退为单线程；置 ``WSMC_OVERLAPPED=1`` 且
    在固态上才改用异步提交（实测完整扫描里无收益，见 ``prefer_overlapped_read``）。
    """
    rec_size = boot.record_size
    if runs is None or usable is None:
        runs, usable, rec_size = resolve_mft_layout(handle, boot)

    if usable <= 0:
        return rec_size
    if len(dest) < usable:
        raise MftIoError("MFT destination buffer too small")

    jobs = _plan_read_jobs(runs, boot.cluster_size)
    jobs = [
        (bo, do, min(ln, usable - bo))
        for bo, do, ln in jobs
        if bo < usable and min(ln, usable - bo) > 0
    ]

    # 异步读默认关闭，置 WSMC_OVERLAPPED=1 且在固态上才启用；
    # 其余情况保持原有的多线程同步读，机械盘退为单线程顺序读
    use_async = bool(
        drive_letter and len(jobs) > 1 and prefer_overlapped_read(drive_letter)
    )
    if use_async:
        done_total = 0

        def _on_seg(blob_off: int, length: int) -> None:
            nonlocal done_total
            done_total = max(done_total, min(blob_off + length, usable))
            if on_bytes is not None:
                on_bytes(done_total, usable)
            if on_range is not None:
                on_range(blob_off, length)

        read_handle = open_volume(drive_letter, overlapped=True)
        try:
            read_segments_overlapped(
                read_handle,
                jobs,
                dest,
                0,
                on_segment=_on_seg,
                cancel=cancel,
            )
        finally:
            close_handle(read_handle)
    else:
        read_threads = max(1, int(threads)) if threads else _READ_THREADS
        if drive_letter:
            try:
                from ..store import is_rotational_drive

                if is_rotational_drive(drive_letter) is True:
                    read_threads = 1
            except Exception:  # noqa: BLE001
                pass

        if drive_letter and len(jobs) > 1 and read_threads > 1:
            _read_jobs_concurrent(
                drive_letter,
                dest,
                jobs,
                on_bytes=on_bytes,
                on_range=on_range,
                cancel=cancel,
                total_est=usable,
                threads=read_threads,
            )
        else:
            total = 0
            for lcn, length in runs:
                if cancel and cancel():
                    raise MftIoError("cancelled")
                if length <= 0:
                    continue
                write_len = min(length, usable - total)
                if write_len <= 0:
                    break
                if lcn >= 0:
                    read_at_into(
                        handle,
                        lcn * boot.cluster_size,
                        dest,
                        total,
                        write_len,
                    )
                # 稀疏 run 也推进 blob 偏移（零填充已由 shm 初值保证）
                if on_range is not None and write_len > 0:
                    on_range(total, write_len)
                total += write_len
                if on_bytes is not None:
                    on_bytes(total, usable)

    if apply_usa_now:
        bps = boot.bytes_per_sector
        n = usable // rec_size
        for i in range(n):
            start = i * rec_size
            if dest[start : start + 4] == b"FILE":
                apply_usa(dest, bps, start=start, length=rec_size)
    return rec_size


def load_mft_blob(
    handle: wintypes.HANDLE,
    boot: BootInfo,
    *,
    on_bytes: Callable[[int, int], None] | None = None,
    cancel: Callable[[], bool] | None = None,
    drive_letter: str | None = None,
) -> tuple[bytearray, int]:
    """读取全部 $MFT 到一块 ``bytearray``（USA 已就地修复），返回 ``(blob, record_size)``。

    - 大 run 切 16MiB 段，默认多句柄并发同步读（``drive_letter`` 有值时）
    - ``ReadFile`` 直接写入 ``blob`` 偏移，避免 ``bytes`` 中转拷贝
    """
    runs, usable, rec_size = resolve_mft_layout(handle, boot)
    blob = bytearray(usable)
    fill_mft_buffer(
        handle,
        boot,
        blob,
        runs=runs,
        usable=usable,
        on_bytes=on_bytes,
        cancel=cancel,
        drive_letter=drive_letter,
        apply_usa_now=True,
    )
    return blob, rec_size


def load_mft_records(
    handle: wintypes.HANDLE,
    boot: BootInfo,
    *,
    on_bytes: Callable[[int, int], None] | None = None,
    cancel: Callable[[], bool] | None = None,
    drive_letter: str | None = None,
) -> tuple[list[memoryview], int]:
    """读取全部 MFT 文件记录，返回 ``(records, record_size)``。"""
    blob, rec_size = load_mft_blob(
        handle,
        boot,
        on_bytes=on_bytes,
        cancel=cancel,
        drive_letter=drive_letter,
    )
    n = len(blob) // rec_size
    mv_all = memoryview(blob)
    records = [mv_all[i * rec_size : (i + 1) * rec_size] for i in range(n)]
    return records, rec_size
