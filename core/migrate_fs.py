"""迁移用到的底层文件操作：长路径前缀、联接判断、复制、校验、卷文件系统查询。"""

from __future__ import annotations

import os
import shutil
import stat
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any


class MigrateError(Exception):
    """可预期的迁移失败（message 为机器键，调用方负责 i18n）。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _is_reparse(path: str) -> bool:
    """路径是否为重解析点（junction / 符号链接 / 其它，委托 ``core.fs_paths``）。"""
    from .fs_paths import is_reparse_point

    return is_reparse_point(_fs_path(path))


def _fs_path(path: str) -> str:
    """超长绝对路径转扩展长度形式（``\\\\?\\``），其余原样返回。

    Windows 没开 ``LongPathsEnabled`` 时文件 API 的路径上限是 260 个字符，
    ``\\\\?\\`` 前缀跳过这项检查。``os.walk`` / ``os.scandir`` 走目录枚举，
    不受上限影响，只有真正打开文件的调用需要转换。传入的可能是相对路径，
    所以先取绝对路径。末段（文件名）按原名保留：``normpath`` 会吃掉结尾的
    空格和点，那种名字只能靠 ``\\\\?\\`` 访问，还原后才能指向正确的文件。
    """
    if os.name != "nt" or not path or path.startswith(_LONG_PREFIX):
        return path
    try:
        p = os.path.normpath(os.path.abspath(path)).replace("/", "\\")
        tail = os.path.basename(path)
        if tail and tail not in (".", ".."):
            p = os.path.join(os.path.dirname(p), tail)
    except (OSError, ValueError):
        return path
    if len(p) < _LONG_AT:
        return path
    if p.startswith("\\\\"):
        return _LONG_PREFIX + "UNC" + p[1:]
    return _LONG_PREFIX + p


def _reset_tree_for_cleanup(root: str) -> None:
    """对残留的失败复制目标树自顶向下解锁权限（严格跳过重解析点，只清副本）。"""
    if os.name != "nt" or not root or _is_reparse(root):
        return
    from .migrate_acl import reset_path_for_cleanup

    stack = [root]
    while stack:
        cur = stack.pop()
        if _is_reparse(cur):
            continue
        reset_path_for_cleanup(cur)
        try:
            with os.scandir(_fs_path(cur)) as it:
                entries = list(it)
        except OSError:
            continue
        for entry in entries:
            p = entry.path
            if _is_reparse(p):
                continue
            reset_path_for_cleanup(p)
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(p)
            except OSError:
                pass


def _rmtree(path: str) -> None:
    """删整棵目录树，失败不抛。

    清理复制产物用：超长路径要带扩展前缀，只读项要先清属性（Windows 的
    删除 API 对只读项一律拒绝），遇到带限制性 ACL 的失败副本时解锁权限再试一次，
    清不掉的就留着，不阻断调用方。
    """
    if not path or not os.path.lexists(_fs_path(path)):
        return
    try:
        shutil.rmtree(_fs_path(path), onexc=_rmtree_retry)
    except OSError:
        pass
    if os.name == "nt" and os.path.lexists(_fs_path(path)) and not _is_reparse(path):
        _reset_tree_for_cleanup(path)
        try:
            shutil.rmtree(_fs_path(path), onexc=_rmtree_retry)
        except OSError:
            pass


def _rmtree_retry(func, path: str, exc: BaseException) -> None:
    """被拒的项清掉只读属性重试一次；仍失败且非链接时尝试重置目标副本 ACL 再试。"""
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
        return
    except OSError:
        pass
    if os.name == "nt" and not _is_reparse(path):
        try:
            from .migrate_acl import reset_path_for_cleanup

            if reset_path_for_cleanup(path):
                func(path)
        except OSError:
            pass


def _drop_path(path: str) -> None:
    """删掉一个条目：链接只删链接本身，目录删整棵树，文件直接删。

    补齐时按变化清单删目标侧多出来的东西用。删不掉不抛：重试与只读属性
    的处理都在 ``_rmtree`` 里，这里只保证「链接不被当成目录树删掉」。
    """
    fs = _fs_path(path)
    if not os.path.lexists(fs):
        return
    if _is_reparse(path):
        try:
            os.unlink(fs)
        except OSError:
            try:
                os.rmdir(fs)
            except OSError:
                pass
        return
    if os.path.isdir(fs):
        _rmtree(path)
        return
    try:
        os.chmod(fs, stat.S_IWRITE)
    except OSError:
        pass
    try:
        os.unlink(fs)
    except OSError:
        pass


def _link_target(path: str) -> str:
    """重解析点的链接目标；读不出目标的（非链接类重解析点）返回空串。"""
    try:
        return os.readlink(_fs_path(path))
    except OSError:
        return ""


def _is_link(path: str) -> bool:
    """路径是否为读得出目标的链接（符号链接或目录联接）。"""
    return _is_reparse(path) and bool(_link_target(path))


def _rebuild_link(src: str, dst: str, target: str, *, is_dir: bool) -> bool:
    """在 ``dst`` 处按 ``src`` 的链接重建，成功返回真。

    目标不存在（悬空链接）也能建出链接。先试符号链接；目录链接在没权限
    （非管理员且没开开发者模式）时退回目录联接，建 junction 不需要提权。
    """
    try:
        os.symlink(target, _fs_path(dst), target_is_directory=is_dir)
    except OSError:
        pass
    else:
        try:
            shutil.copystat(_fs_path(src), _fs_path(dst), follow_symlinks=False)
        except (OSError, NotImplementedError):
            pass
        return True
    if not is_dir or os.name != "nt":
        return False
    abs_target = target
    if not os.path.isabs(abs_target):
        abs_target = os.path.join(os.path.dirname(src), abs_target)
    try:
        import _winapi

        _winapi.CreateJunction(os.path.abspath(abs_target), _fs_path(dst))
    except (OSError, ImportError):
        return False
    return True


def _same_path(a: str, b: str) -> bool:
    from .fs_paths import same_path

    return same_path(a, b)


def _volume_fs(path: str) -> str:
    """路径所在卷的文件系统名（NTFS、FAT32、exFAT 等），取不到返回空串。

    迁移只允许同种文件系统之间进行。底层统一委托 :func:`core.win_env.get_volume_filesystem`。
    """
    from .win_env import get_volume_filesystem

    return get_volume_filesystem(path)


def _unique_path(base: str) -> str:
    """生成不冲突的路径（``base`` 已存在则加序号）。"""
    candidate = base
    i = 1
    while os.path.exists(candidate):
        candidate = f"{base} ({i})"
        i += 1
    return candidate


def _walk_error(exc: OSError) -> None:
    """目录遍历被拒（无权限等）时中止，不让读不到的目录被当成空目录。"""
    raise MigrateError(f"unreadable:{exc.filename or ''}")


def _size_of(path: str) -> int:
    """单个文件的字节数，取不到算 0（进度用，不该为此中断迁移）。"""
    try:
        return int(os.path.getsize(_fs_path(path)))
    except OSError:
        return 0


def _walk_total(root: str, *, cancel: Callable[[], bool]) -> tuple[int, int]:
    """扫一遍源目录，统计文件数与总字节（用于进度百分比）。

    递归 ``os.scandir``，文件大小直接用目录项自带的（NTFS 上目录枚举就
    带回来了，不必为每个文件再查一次盘）。不跟随符号链接/重解析点子目录，
    避免死循环与重复计算；大小读不到的条目算进文件数但不计字节。
    """
    from .fs_paths import _stat_is_reparse

    files = 0
    total = 0
    stack = [root]
    while stack:
        if cancel and cancel():
            raise MigrateError("cancelled")
        cur = stack.pop()
        try:
            with os.scandir(_fs_path(cur)) as it:
                entries = list(it)
        except OSError as exc:
            _walk_error(exc)
            continue
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
                attrs = int(getattr(st, "st_file_attributes", 0))
                is_rep = _stat_is_reparse(st)
                is_dir = bool(attrs & 0x10) or entry.is_dir(follow_symlinks=False) or (
                    is_rep and entry.is_dir(follow_symlinks=True)
                )
            except OSError:
                st = None
                is_rep = _is_reparse(entry.path)
                try:
                    is_dir = entry.is_dir()
                except OSError:
                    is_dir = False
            if is_dir:
                if not is_rep:
                    stack.append(entry.path)
                continue
            if st is not None:
                total += int(st.st_size)
            files += 1
    return files, total


def _walk_stats(
    root: str, *, cancel: Callable[[], bool], skip: set[str] | None = None
) -> tuple[int, int, int]:
    """扫一遍目录树，返回 ``(目录数, 文件数, 总字节数)``。

    口径与 ``_walk_files`` 一致：重解析点目录不递归也不计入，``skip`` 里的
    条目不计入，大小读不到的算进文件数但不计字节。用目录项自带的大小，
    不为每个文件再查一次盘。10 万个文件两边各扫一遍约 0.5 秒。
    """
    skip = skip or set()
    dirs = 0
    files = 0
    total = 0
    stack: list[tuple[str, str]] = [("", root)]
    while stack:
        if cancel and cancel():
            raise MigrateError("cancelled")
        prefix, cur = stack.pop()
        try:
            with os.scandir(_fs_path(cur)) as it:
                entries = list(it)
        except OSError as exc:
            _walk_error(exc)
            continue
        for entry in entries:
            rel = prefix + entry.name
            try:
                is_dir = entry.is_dir()
            except OSError:
                is_dir = False
            if is_dir:
                if _is_reparse(entry.path):
                    continue
                dirs += 1
                stack.append((rel + os.sep, entry.path))
                continue
            if rel in skip:
                continue
            try:
                total += entry.stat().st_size
            except OSError:
                pass
            files += 1
    return dirs, files, total


def _path_key(rel: str) -> str:
    """两侧比对用的排序键：分隔符换成 ``\0``，与 ``_walk_files`` 的顺序一致。"""
    return rel.replace(os.sep, "\0")


def _scandir_sorted(root: str, *, cancel: Callable[[], bool]) -> list[os.DirEntry]:
    """读一层目录，按名字排序返回目录项；链接目录（重解析点）不列进来。"""
    out: list[os.DirEntry] = []
    try:
        with os.scandir(_fs_path(root)) as it:
            for entry in it:
                if cancel and cancel():
                    raise MigrateError("cancelled")
                try:
                    if entry.is_dir() and _is_reparse(entry.path):
                        continue
                except OSError:
                    pass
                out.append(entry)
    except OSError as exc:
        _walk_error(exc)
    out.sort(key=lambda e: e.name)
    return out


def _walk_files(
    root: str, *, cancel: Callable[[], bool], skip: set[str] | None = None
) -> Iterator[tuple[str, int, float]]:
    """按固定顺序逐个产出 ``(相对路径, 字节数, 修改时间)``，用于两边比对。

    每层按名字排序，子目录的条目紧跟在它自己的位置，于是同一棵树的输出
    顺序就是按 ``_path_key`` 排的（分隔符当作 ``\0``，比文件名里任何合法
    字符都小）。两侧同时推进就是同一份顺序，可以边比边丢，不用把两棵树
    的文件清单都留在内存里。不跟随重解析点子目录，和复制阶段保持一致。

    ``skip`` 里的相对路径直接跳过，两侧传同一份，行序不会错位。
    """
    skip = skip or set()
    stack: list[tuple[str, list[os.DirEntry], int]] = [
        ("", _scandir_sorted(root, cancel=cancel), 0)
    ]
    while stack:
        prefix, entries, idx = stack.pop()
        if idx >= len(entries):
            continue
        entry = entries[idx]
        stack.append((prefix, entries, idx + 1))
        rel = prefix + entry.name
        try:
            is_dir = entry.is_dir()
        except OSError:
            is_dir = False
        if is_dir:
            stack.append((rel + os.sep, _scandir_sorted(entry.path, cancel=cancel), 0))
            continue
        if rel in skip:
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        yield (rel, st.st_size, st.st_mtime)


def _copy_file(
    src: str,
    dst: str,
    *,
    cancel: Callable[[], bool],
    buf_size: int = 1024 * 1024,
    on_chunk: Callable[[int], None] | None = None,
) -> None:
    """逐 chunk 复制单个文件，每 chunk 检查取消；末尾用 ``copystat`` 保留元数据。

    代替 ``shutil.copy2``：``copy2`` 一次系统调用把整个文件拷完，没法在
    大文件中途打断。分块读写后取消（含空目录、大文件）都能真正中断。

    ``on_chunk`` 每写完一块就拿到这一块的字节数，交给调用方累计；单个
    大文件要写几十秒，靠它把进度在途中报出去。
    """
    try:
        with open(_fs_path(src), "rb") as fin, open(_fs_path(dst), "wb") as fout:
            while True:
                if cancel and cancel():
                    raise MigrateError("cancelled")
                chunk = fin.read(buf_size)
                if not chunk:
                    break
                fout.write(chunk)
                if on_chunk:
                    on_chunk(len(chunk))
        shutil.copystat(_fs_path(src), _fs_path(dst))
    except OSError as exc:
        raise MigrateError(f"copy:{os.path.basename(src)}:{exc}") from exc


# 只有 Windows 有 CopyFileExW。
_SYSCALL_COPY = os.name == "nt"

# 超过此大小（或大小未知）时挂载进度回调；小文件走无回调内核快速通道，仍通过 pbCancel 支持取消。
_CALLBACK_MIN_SIZE = 4 * 1024 * 1024

# 进度回调字节节流步长（1MB），兼顾进度平滑与极低跨语言回调开销。
_PROGRESS_STEP_BYTES = 1024 * 1024

# 超过此大小的大单文件尝试启用 COPY_FILE_NO_BUFFERING（无缓冲直写），
# 经同机基准实测在 256MB 起即可消除系统页缓存挤占并保持跨盘满速吞吐；
# 不支持的卷或属性场景自动回落普通 CopyFileExW。
_UNBUFFERED_MIN_SIZE = 256 * 1024 * 1024

# Win32 CopyFileExW 常量
_PROGRESS_CONTINUE = 0
_PROGRESS_CANCEL = 1
_COPY_FILE_NO_BUFFERING = 0x00001000
_ERROR_FILE_NOT_FOUND = 2
_ERROR_PATH_NOT_FOUND = 3
_ERROR_ACCESS_DENIED = 5
_ERROR_REQUEST_ABORTED = 1235

# 明确与「无缓冲模式本身不兼容」无关的错误码（磁盘满、共享占用、设备未就绪、CRC 等），
# 遇此类错误立即报错，绝不回落普通缓冲复制重拷一遍。
_UNBUFFERED_NO_FALLBACK_ERRORS = frozenset(
    {
        _ERROR_FILE_NOT_FOUND,
        _ERROR_PATH_NOT_FOUND,
        19,   # ERROR_WRITE_PROTECT
        21,   # ERROR_NOT_READY
        23,   # ERROR_CRC
        32,   # ERROR_SHARING_VIOLATION
        33,   # ERROR_LOCK_VIOLATION
        39,   # ERROR_HANDLE_DISK_FULL
        112,  # ERROR_DISK_FULL
    }
)

_K32_LOCK = threading.Lock()
_K32_DLL: Any = None
_PROGRESS_CB_TYPE: Any = None


def _get_kernel32() -> tuple[Any, Any]:
    """惰性加载私有 kernel32 WinDLL 与 CopyFileExW 回调原型，避免每次复制重复初始化。"""
    global _K32_DLL, _PROGRESS_CB_TYPE
    if _K32_DLL is not None and _PROGRESS_CB_TYPE is not None:
        return _K32_DLL, _PROGRESS_CB_TYPE
    with _K32_LOCK:
        if _K32_DLL is None or _PROGRESS_CB_TYPE is None:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CopyFileExW.restype = wintypes.BOOL
            k32.CopyFileExW.argtypes = (
                wintypes.LPCWSTR,
                wintypes.LPCWSTR,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.POINTER(wintypes.BOOL),
                wintypes.DWORD,
            )
            cb_type = ctypes.WINFUNCTYPE(
                wintypes.DWORD,
                ctypes.c_int64,  # TotalFileSize
                ctypes.c_int64,  # TotalBytesTransferred
                ctypes.c_int64,  # StreamSize
                ctypes.c_int64,  # StreamBytesTransferred
                wintypes.DWORD,  # dwStreamNumber
                wintypes.DWORD,  # dwCallbackReason
                wintypes.HANDLE,  # hSourceFile
                wintypes.HANDLE,  # hDestinationFile
                ctypes.c_void_p,  # lpData
            )
            _K32_DLL = k32
            _PROGRESS_CB_TYPE = cb_type
    return _K32_DLL, _PROGRESS_CB_TYPE


def _make_cancel_flag() -> Any:
    """创建一个可供多线程共享给 CopyFileExW pbCancel 的原生整型标志位。"""
    if os.name != "nt":
        return None
    from ctypes import wintypes

    return wintypes.BOOL(0)


def _lstat_regular_file(fs_path: str) -> os.stat_result | None:
    """仅当路径存在且为普通文件（非重解析点、非目录）时返回 lstat 结果，否则返回 None。"""
    from .fs_paths import _stat_is_reparse

    if not fs_path:
        return None
    try:
        st = os.lstat(fs_path)
    except OSError:
        return None
    if _stat_is_reparse(st):
        return None
    attrs = int(getattr(st, "st_file_attributes", 0))
    if stat.S_ISDIR(getattr(st, "st_mode", 0)) or bool(attrs & 0x10):
        return None
    return st


def _cleanup_partial_file(dst: str) -> None:
    """清理取消或失败后可能残留的目标普通文件半成品（严禁误删目录或重解析点）。"""
    fs = _fs_path(dst)
    st = _lstat_regular_file(fs)
    if st is None:
        return
    if not (st.st_mode & stat.S_IWRITE):
        try:
            os.chmod(fs, stat.S_IWRITE)
        except OSError:
            pass
    try:
        os.unlink(fs)
    except OSError:
        pass


def _copy_file_win_ex(
    src: str,
    dst: str,
    *,
    size: int = -1,
    cancel: Callable[[], bool] | None = None,
    cancel_flag: Any = None,
    on_chunk: Callable[[int], None] | None = None,
    unbuffered: bool = False,
    progress_step_bytes: int = _PROGRESS_STEP_BYTES,
    target_known_absent: bool = False,
    stats: dict[str, Any] | None = None,
) -> None:
    """通过 Windows 原生 ``CopyFileExW`` 复制单个文件（支持进度节流、即时取消、自动清理与无缓冲回落）。

    - 小文件（含 0 字节空文件）在未要求 ``on_chunk`` 且通过共享 ``cancel_flag`` 控取消时可免挂回调，零跨语言开销；
    - 中大文件、大小未知（``size < 0``）或需要块级进度时挂载 ``LPPROGRESS_ROUTINE`` 回调，按字节步长节流上报增量；
    - 取消时返回 ``PROGRESS_CANCEL`` 并同步置 ``pbCancel``，外层在确认目标新建或已被改动时再做半成品兜底清理；
    - 开启 ``unbuffered=True`` 时先尝试 ``COPY_FILE_NO_BUFFERING``，遇非取消错误自动回落普通内核复制。
    """
    if (cancel_flag is not None and bool(cancel_flag.value)) or (cancel and cancel()):
        raise MigrateError("cancelled")

    import ctypes
    from ctypes import wintypes

    k32, cb_type = _get_kernel32()
    src_fs = _fs_path(src)
    dst_fs = _fs_path(dst)
    if target_known_absent:
        existed_before = False
        before_sig: tuple[int, int] | None = None
    else:
        st_before = _lstat_regular_file(dst_fs)
        existed_before = st_before is not None or os.path.lexists(dst_fs)
        before_sig = (
            (int(st_before.st_size), int(st_before.st_mtime_ns))
            if st_before is not None
            else None
        )

    shared_cancel = cancel_flag
    step = max(64 * 1024, int(progress_step_bytes or _PROGRESS_STEP_BYTES))
    use_callback = (on_chunk is not None) or (
        cancel is not None and (size < 0 or size >= _CALLBACK_MIN_SIZE)
    )
    # 带回调时传独立本地 pbCancel，避免回调因异常返回 PROGRESS_CANCEL 被内核顺手写 1 污染外部共享标志；
    # 无回调快速路径直接传共享 cancel_flag，供内核免 Python 回调直接感知外部取消。
    pb_cancel = (
        wintypes.BOOL(0)
        if use_callback
        else (shared_cancel if shared_cancel is not None else wintypes.BOOL(0))
    )

    def _dst_modified(wrote_any: bool) -> bool:
        if wrote_any:
            return True
        if not existed_before:
            return True
        if before_sig is None:
            return False
        st_now = _lstat_regular_file(dst_fs)
        if st_now is None:
            return False
        return (int(st_now.st_size), int(st_now.st_mtime_ns)) != before_sig

    def _run_once(
        copy_flags: int,
    ) -> tuple[bool, int, int, bool, bool, BaseException | None]:
        reported = 0
        wrote_any = False
        cb_cancelled = False
        cb_error: BaseException | None = None
        cb_ref = None
        cb_ptr = None

        if use_callback:
            def _progress_cb(
                total_size: int,
                total_transferred: int,
                _stream_size: int,
                _stream_transferred: int,
                _stream_num: int,
                _reason: int,
                _h_src: int,
                _h_dst: int,
                _data: int,
            ) -> int:
                nonlocal reported, wrote_any, cb_cancelled, cb_error
                try:
                    transferred = int(total_transferred)
                    if transferred > 0:
                        wrote_any = True
                    if (
                        pb_cancel.value
                        or (shared_cancel is not None and bool(shared_cancel.value))
                        or (cancel is not None and cancel())
                    ):
                        pb_cancel.value = 1
                        cb_cancelled = True
                        return _PROGRESS_CANCEL
                    if on_chunk is not None:
                        delta = transferred - reported
                        if delta >= step or (
                            total_size > 0
                            and transferred >= int(total_size)
                            and delta > 0
                        ):
                            on_chunk(delta)
                            reported = transferred
                except BaseException as exc:  # noqa: BLE001 - 禁止 Python 异常越过 C 回调边界
                    # 仅中止当前这一次 CopyFileExW，不污染外部共享 cancel_flag
                    cb_error = exc
                    return _PROGRESS_CANCEL
                return _PROGRESS_CONTINUE

            cb_ref = cb_type(_progress_cb)
            cb_ptr = ctypes.cast(cb_ref, ctypes.c_void_p)

        ok = bool(
            k32.CopyFileExW(
                src_fs,
                dst_fs,
                cb_ptr,
                None,
                ctypes.byref(pb_cancel),
                wintypes.DWORD(copy_flags),
            )
        )
        code = 0 if ok else int(ctypes.get_last_error() or 0)
        # 显式保活回调引用直至系统调用完全返回
        _ = cb_ref
        return ok, code, reported, wrote_any, cb_cancelled, cb_error

    def _rollback_reported(reported: int) -> None:
        if on_chunk is not None and reported > 0:
            try:
                on_chunk(-reported)
            except Exception:  # noqa: BLE001
                pass

    flags = _COPY_FILE_NO_BUFFERING if unbuffered else 0
    readonly_retried = False
    unbuf_retried = False

    while True:
        ok, code, reported, wrote_any, cb_cancelled, cb_error = _run_once(flags)
        if ok:
            if stats is not None:
                stats["unbuffered"] = bool(flags & _COPY_FILE_NO_BUFFERING)
                stats["used_callback"] = use_callback
            return

        if cb_error is not None:
            _rollback_reported(reported)
            if _dst_modified(wrote_any):
                _cleanup_partial_file(dst)
            if isinstance(cb_error, MigrateError):
                raise cb_error
            raise MigrateError(f"copy:{os.path.basename(src)}:{cb_error}") from cb_error

        is_cancelled = (
            code == _ERROR_REQUEST_ABORTED
            or cb_cancelled
            or bool(pb_cancel.value)
            or (shared_cancel is not None and bool(shared_cancel.value))
            or (cancel is not None and cancel())
        )
        if is_cancelled:
            _rollback_reported(reported)
            if _dst_modified(wrote_any):
                _cleanup_partial_file(dst)
            raise MigrateError("cancelled")

        # 覆盖已存在的只读普通目标文件时先清只读属性重试一次（不碰目录或符号链接）
        if code == _ERROR_ACCESS_DENIED and not readonly_retried:
            st_ro = _lstat_regular_file(dst_fs)
            if st_ro is not None and not (st_ro.st_mode & stat.S_IWRITE):
                readonly_retried = True
                try:
                    os.chmod(dst_fs, stat.S_IWRITE)
                except OSError:
                    pass
                else:
                    _rollback_reported(reported)
                    continue

        # 无缓冲直写遇到不支持的卷、压缩/加密边界或驱动异常时自动回落普通内核复制；
        # 磁盘满、文件被占用、设备未就绪等业务/介质硬错误直接报错，不白白重拷。
        if (
            (flags & _COPY_FILE_NO_BUFFERING)
            and not unbuf_retried
            and code not in _UNBUFFERED_NO_FALLBACK_ERRORS
        ):
            unbuf_retried = True
            _rollback_reported(reported)
            if _dst_modified(wrote_any):
                _cleanup_partial_file(dst)
                if not os.path.lexists(dst_fs):
                    existed_before = False
                    before_sig = None
            if stats is not None:
                stats["unbuffered_fallback"] = True
                stats["unbuffered_fallback_code"] = code
            flags &= ~_COPY_FILE_NO_BUFFERING
            readonly_retried = False
            continue

        _rollback_reported(reported)
        if _dst_modified(wrote_any):
            _cleanup_partial_file(dst)
        detail = ctypes.FormatError(code).strip() or f"error {code}"
        raise MigrateError(f"copy:{os.path.basename(src)}:{detail}")


def _copy_file_win(src: str, dst: str) -> None:
    """兼容旧入口：委托给 ``_copy_file_win_ex`` 执行无回调内核复制。"""
    _copy_file_win_ex(src, dst, size=1)


def _copy_one(
    src: str,
    dst: str,
    size: int,
    *,
    cancel: Callable[[], bool] | None,
    on_chunk: Callable[[int], None] | None = None,
    cancel_flag: Any = None,
    unbuffered: bool | None = None,
    target_known_absent: bool = False,
    stats: dict[str, Any] | None = None,
) -> None:
    """复制单个文件：Windows 下统一走 ``CopyFileExW`` 内核可中断通道，非 Windows 走分块复制。

    当未显式指定 ``unbuffered`` 时，仅在文件达到无缓冲阈值且确认源与目标位于两块不同物理磁盘时
    自动开启 ``COPY_FILE_NO_BUFFERING``，避免同物理盘分区之间搬运大文件反而变慢。
    """
    if _SYSCALL_COPY:
        use_unbuf = (
            _should_use_unbuffered(src, dst, size)
            if unbuffered is None
            else bool(unbuffered)
        )
        _copy_file_win_ex(
            src,
            dst,
            size=size,
            cancel=cancel,
            cancel_flag=cancel_flag,
            on_chunk=on_chunk,
            unbuffered=use_unbuf,
            target_known_absent=target_known_absent,
            stats=stats,
        )
        return
    _copy_file(src, dst, cancel=cancel or (lambda: False), on_chunk=on_chunk)


# 卷属性缓存有效期（秒）：兼顾单次迁移免重复探测与外置存储拔插换盘时效。
_DRIVE_CACHE_TTL_S = 60.0

# 保护三大卷属性缓存与按 (缓存名, 卷键) 单飞锁表（适配 Python 3.14t 无 GIL 并发）。
_DRIVE_CACHE_LOCK = threading.Lock()
_DRIVE_PROBE_LOCKS: dict[tuple[str, str], threading.Lock] = {}

# 每个卷设备缓存 (探测时间戳, 物理磁盘编号集合 / 是否可移动介质)，探测失败不缓存。
_PHYSICAL_DISKS_CACHE: dict[str, tuple[float, frozenset[int]]] = {}
_REMOVABLE_DRIVE_CACHE: dict[str, tuple[float, bool]] = {}


def _normalize_device_key(device: str) -> str:
    """将卷设备或盘符标识规范化为 ``\\\\.\\X:``，空串、纯前缀或非法输入返回空串。"""
    raw = str(device or "").strip()
    if not raw:
        return ""
    if raw.startswith("\\\\.\\"):
        raw = raw[4:]
    if raw.endswith(("\\", "/")):
        raw = raw.rstrip("\\/")
    if len(raw) == 2 and raw[1] == ":" and "A" <= raw[0].upper() <= "Z":
        return "\\\\.\\" + raw[0].upper() + ":"
    if len(raw) == 1 and "A" <= raw.upper() <= "Z":
        return "\\\\.\\" + raw.upper() + ":"
    return ""


def _get_probe_lock(cache_name: str, key: str) -> threading.Lock:
    with _DRIVE_CACHE_LOCK:
        lock = _DRIVE_PROBE_LOCKS.get((cache_name, key))
        if lock is None:
            lock = threading.Lock()
            _DRIVE_PROBE_LOCKS[(cache_name, key)] = lock
        return lock


def _probe_cached_entry(
    cache_name: str,
    cache: dict[str, tuple[float, Any]],
    key: str,
    probe_fn: Callable[[], tuple[Any, bool, float | None]],
) -> tuple[Any, float | None]:
    """线程安全单飞缓存：TTL 内直接命中，未命中按 (缓存名, 卷) 单飞探测，失败不负缓存。"""
    with _DRIVE_CACHE_LOCK:
        now = time.monotonic()
        cached = cache.get(key)
        if cached is not None and (now - cached[0]) < _DRIVE_CACHE_TTL_S:
            return cached[1], cached[0]

    probe_lock = _get_probe_lock(cache_name, key)
    with probe_lock:
        with _DRIVE_CACHE_LOCK:
            now = time.monotonic()
            cached = cache.get(key)
            if cached is not None and (now - cached[0]) < _DRIVE_CACHE_TTL_S:
                return cached[1], cached[0]

        value, cacheable, entry_ts = probe_fn()
        with _DRIVE_CACHE_LOCK:
            now = time.monotonic()
            if cacheable:
                ts = now if entry_ts is None else min(now, float(entry_ts))
                cache[key] = (ts, value)
                return value, ts
            cache.pop(key, None)
            return value, None


def _physical_disks(device: str) -> frozenset[int] | None:
    """查询单个卷设备对应的物理磁盘编号集合（委托 :func:`core.win_env.volume_physical_disks`）。"""
    from .win_env import volume_physical_disks

    return volume_physical_disks(device)


def _is_removable_drive(device: str) -> bool | None:
    """探测卷设备是否为可移动或非固定介质（委托 ``win_env.is_removable_drive``）。"""
    from .win_env import is_removable_drive

    key = _normalize_device_key(device)
    if not key:
        return None
    return is_removable_drive(key[4:])


def _cached_removable_drive_with_ts(device: str) -> tuple[bool | None, float | None]:
    key = _normalize_device_key(device)
    if not key:
        return None, None

    def _probe() -> tuple[bool | None, bool, float | None]:
        res = _is_removable_drive(key)
        if res is None:
            return None, False, None
        return bool(res), True, None

    return _probe_cached_entry("removable", _REMOVABLE_DRIVE_CACHE, key, _probe)


def _cached_removable_drive(device: str) -> bool | None:
    val, _ts = _cached_removable_drive_with_ts(device)
    return val


def _cached_physical_disks(device: str) -> frozenset[int] | None:
    key = _normalize_device_key(device)
    if not key:
        return None

    def _probe() -> tuple[frozenset[int] | None, bool, float | None]:
        disks = _physical_disks(key)
        if not disks:
            return None, False, None
        return disks, True, None

    val, _ts = _probe_cached_entry("physical", _PHYSICAL_DISKS_CACHE, key, _probe)
    return val


def _is_cross_physical_disk(src: str, dst: str) -> bool:
    """判断源路径与目标路径是否确认为两块无交集的独立物理磁盘。

    单物理盘分出的 C/D 盘、同盘符路径、共享磁盘的跨区卷、UNC 或探测失败一律返回 ``False``。
    """
    if os.name != "nt" or not src or not dst:
        return False
    src_dev = _device_path(src)
    dst_dev = _device_path(dst)
    if not src_dev or not dst_dev or src_dev == dst_dev:
        return False
    src_disks = _cached_physical_disks(src_dev)
    dst_disks = _cached_physical_disks(dst_dev)
    if not src_disks or not dst_disks:
        return False
    return src_disks.isdisjoint(dst_disks)


def _should_use_unbuffered(src: str, dst: str, size: int) -> bool:
    """自动策略：仅大文件（>= _UNBUFFERED_MIN_SIZE）且跨两块独立固定物理磁盘时开启无缓冲直写。"""
    if size < _UNBUFFERED_MIN_SIZE or not _is_cross_physical_disk(src, dst):
        return False
    src_dev = _device_path(src)
    dst_dev = _device_path(dst)
    # 确认为 U 盘、读卡器等可移动/非固定介质时关闭无缓冲直写，避免闪存主控兼容性异常
    if _cached_removable_drive(src_dev) is True or _cached_removable_drive(dst_dev) is True:
        return False
    return True


# 固态盘并行复制默认线程数上限（结合逻辑核数自适应，12 线程经同机十万级小文件实测为最优甜点）；
# 机械盘上并发读/写都会引发磁头随机寻道退化，探测不出介质类型时同样回落单线程。
_COPY_THREADS_SSD_MIN = 4
_COPY_THREADS_SSD_MAX = 12
_COPY_THREADS_HDD = 1

# 兼容旧符号引用
_COPY_THREADS_SSD = _COPY_THREADS_SSD_MAX

# 每个卷设备缓存 (探测时间戳, 推荐线程数)（仅缓存明确判定结果，失败不负缓存）。
_COPY_WORKERS_CACHE: dict[str, tuple[float, int]] = {}


def _ssd_copy_threads() -> int:
    """结合 CPU 逻辑核心数计算固态盘推荐复制线程数。"""
    cpus = int(os.cpu_count() or _COPY_THREADS_SSD_MAX)
    return max(_COPY_THREADS_SSD_MIN, min(_COPY_THREADS_SSD_MAX, cpus))


def _device_path(path: str) -> str:
    r"""卷设备路径（``\\.\C:``）；剥离 ``\\?\`` 扩展前缀，非盘符挂载（如 UNC 或卷 GUID）返回空串。"""
    raw = str(path or "").strip()
    if not raw or raw[:8].upper() == "\\\\?\\UNC\\":
        return ""
    if raw.startswith("\\\\?\\"):
        raw = raw[4:]
    if len(raw) < 2 or raw[1] != ":":
        return ""
    drive = os.path.splitdrive(os.path.abspath(raw))[0]
    if len(drive) != 2 or drive[1] != ":" or not ("A" <= drive[0].upper() <= "Z"):
        return ""
    return "\\\\.\\" + drive.upper()


def _incurs_seek_penalty(device: str) -> bool:
    """设备是否须按单线程复制：机械盘、不透传/查询失败或可移动非固定介质均返回真。"""
    from .win_env import is_rotational_drive

    key = _normalize_device_key(device)
    if not key:
        return True
    res = is_rotational_drive(key[4:])
    if res is None or bool(res):
        return True
    if _cached_removable_drive(key) is True:
        return True
    return False


_DEFAULT_INCURS_SEEK_PENALTY = _incurs_seek_penalty


def _drive_workers_for_device(device: str) -> int:
    """查询并短时缓存单个卷设备的推荐复制线程数（探测失败不负缓存且对齐上游 TTL）。"""
    key = _normalize_device_key(device)
    if not key:
        return _COPY_THREADS_HDD

    def _probe() -> tuple[int, bool, float | None]:
        if _incurs_seek_penalty is not _DEFAULT_INCURS_SEEK_PENALTY:
            workers = _COPY_THREADS_HDD if _incurs_seek_penalty(key) else _ssd_copy_threads()
            return workers, True, None

        from .win_env import is_rotational_drive

        rot = is_rotational_drive(key[4:])
        if rot is None:
            return _COPY_THREADS_HDD, False, None
        if rot:
            return _COPY_THREADS_HDD, True, None
        rem, rem_ts = _cached_removable_drive_with_ts(key)
        if rem is True:
            return _COPY_THREADS_HDD, True, rem_ts
        if rem is False:
            return _ssd_copy_threads(), True, rem_ts
        return _ssd_copy_threads(), False, None

    workers, _ts = _probe_cached_entry("workers", _COPY_WORKERS_CACHE, key, _probe)
    return int(workers)


def _copy_workers(dest: str, src: str | None = None) -> int:
    """复制并行线程数：同时检测源卷与目标卷，任一侧为机械盘或无法识别即退回 1 线程。

    源盘若为机械盘，多线程并发读同样会引发随机寻道退化，因此双端均非机械盘才开启并行。
    """
    if os.name != "nt":
        return _COPY_THREADS_HDD
    dst_workers = _drive_workers_for_device(_device_path(dest))
    if dst_workers <= _COPY_THREADS_HDD:
        return _COPY_THREADS_HDD
    if src:
        src_dev = _device_path(src)
        if not src_dev:
            return _COPY_THREADS_HDD
        src_workers = _drive_workers_for_device(src_dev)
        return min(dst_workers, src_workers)
    return dst_workers


_LONG_PREFIX = "\\\\?\\"


# 到这个长度就换扩展长度形式，给后面还可能拼上的名字留余量。
_LONG_AT = 240
