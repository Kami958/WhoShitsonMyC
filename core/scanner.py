"""磁盘遍历：把一个根目录扫描成快照（多线程并行版）。

核心是 :func:`scan_to_snapshot`——并行遍历目录树、自底向上聚合目录大小、
流式写入 SQLite 快照，并回报进度、支持取消。

设计要点（TreeSize 思路：目录级并行）：

- **多 worker 并行枚举**：NTFS 元数据读取可以并行，Python 的
  ``scandir/stat`` 在系统调用期间释放 GIL，多线程有实打实的提速。
  一个目录 = 一个任务，worker 从队列取目录、枚举内容、把子目录再入队。
- **自底向上聚合**：每个目录节点记录「尚未完成的子目录数」，枚举结束且
  所有子目录子树完成时视为完成——此刻聚合大小已知，产出目录行并向父级
  传播。根节点完成 = 整棵树完成。
- **单线程写库**：所有行经队列汇到调用方线程统一写 SQLite，
  连接不跨线程，天然无锁。文件行按目录批量入队，减少队列次数。
- **os.scandir + 单次 stat**：每项一次系统调用取齐属性。
- **无权限目录跳过**：记入 skipped，不中断整体。
- **默认不跟随符号链接/重解析点**：避免死循环与重复计算。
"""

from __future__ import annotations

import os
import shutil
import stat
import queue
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from .i18n import t
from . import applog
from .models import SnapshotMeta, clean_link_target, parse_schedule_run_id
from .snapshot import EntryRow, NullWriter, SnapshotWriter

# 进度回调：progress(files_scanned: int, current_dir: str)
ProgressCallback = Callable[[int, str], None]
# 取消检查：返回 True 时中止扫描
CancelCheck = Callable[[], bool]
# 链接回调：on_link(相对扫描根的路径, 重解析点标签, 原始目标)。每个被记成
# 链接的行触发一次；扫盘途中就能判它指向哪，不必先落库再回头查。
# 在 worker 线程里调用，可能并发。
LinkCallback = Callable[[str, int, str], None]

# 进度推送最短间隔（秒）。必须按墙钟硬节流：evaluate_js 跨桥很贵，
# 绝不能「文件数一变就推」。数字用 worker 已发现量，路径取最近目录。
_PROGRESS_MIN_INTERVAL = 0.22

# 行队列上的结束标记：根目录完成后由持锁方投放，保证是最后一个元素。
_ROWS_DONE = object()
# 任务队列上的退出标记：通知 worker 收工。
_TASK_DONE = object()
# reparse 目录行的哨兵前缀：drain 侧据此识别并累计目录数。
_REPARSE_DIR = "reparse_dir"
# 已完成目录行批次的哨兵前缀（dir_count 已在持锁传播时累加）。
_DIR_BATCH = "dir_batch"
_IS_NT = os.name == "nt"

# 孤立 UTF-16 代理项：任何高位/低位代理码点。合法的增补平面字符在 str 里
# 已是单个码点，不会命中。见 _safe_name。
_LONE_SURROGATE_RE = re.compile("[\ud800-\udfff]")
_LONE_SURROGATE_SEARCH = _LONE_SURROGATE_RE.search
_LONE_SURROGATE_SUB = _LONE_SURROGATE_RE.sub


class ScanCancelled(Exception):
    """扫描被调用方主动取消。"""


@dataclass(slots=True)
class _DirNode:
    """并行遍历中的一个目录节点。

    ``acc``/``pending``/``enumerated`` 只能在持有全局树锁时读写。
    """

    id: int             # 该目录在快照中的行 id
    parent: "_DirNode | None"
    name: str           # 本段名字；根为 ""
    rel: str            # 相对扫描根的路径（进度显示与 skipped 记录用）
    abspath: str        # 绝对路径（可能带 \\?\ 长路径前缀）
    mtime: int = 0      # 目录自身修改时间
    acc: int = 0        # 已聚合的子树大小
    pending: int = 0    # 尚未完成的子目录数
    enumerated: bool = False  # 本目录自身是否已枚举完


def _long_path(path: str) -> str:
    """在 Windows 上为绝对路径加 ``\\\\?\\`` 前缀以突破 260 字符限制。

    非 Windows 平台原样返回。
    """
    if os.name != "nt":
        return path
    norm = os.path.abspath(path)
    if norm.startswith("\\\\?\\"):
        return norm
    if norm.startswith("\\\\"):  # UNC 路径 \\server\share
        return "\\\\?\\UNC\\" + norm[2:]
    return "\\\\?\\" + norm


def _reparse_tag(stat) -> int:
    """取一个目录项的重解析点标签（Windows ``st_reparse_tag``）；非链接为 0。

    0xA0000003=junction（mklink /J），0xA000000C=符号链接（mklink /D），
    其它非零=其它重解析点。非 Windows / 无该字段时返回 0。
    """
    return int(getattr(stat, "st_reparse_tag", 0) or 0)


def _is_reparse_point(stat) -> bool:
    """判断一个目录项是否为符号链接 / junction / 其它重解析点。
    这类项默认不深入，以免死循环或重复计算。尽量稳健地跨版本判断。
    """
    return _reparse_tag(stat) != 0


def _safe_name(name: str) -> str:
    """替换文件名里不成对的 UTF-16 代理项为 U+FFFD，保证可按 UTF-8 编码。

    NTFS 文件名是 WTF-16，个别由异常软件创建的名字会含孤立代理项
    （如 ``\\ud818``）。这种名字经 ``os.scandir`` 原样读入后，sqlite3
    按 UTF-8 绑定参数时抛 UnicodeEncodeError，整次扫描随之失败。
    MFT 解析路径（mft/parse.py）按 ``errors="replace"`` 解码，天然把
    孤立代理项替换成 U+FFFD；本函数让 scandir 路径与其行为对齐。
    """
    if name.isascii():
        return name
    if _LONE_SURROGATE_SEARCH(name) is None:
        return name
    # 每个孤立代理项替换为一个 U+FFFD，与 MFT 解析路径的
    # errors="replace" 行为一致：同一文件两种扫描路径结果相同
    return _LONE_SURROGATE_SUB("\ufffd", name)


def _link_target(path: str) -> str:
    """读出链接指向的真实路径；读不到返回空串。

    ``os.readlink`` 对 junction 与符号链接都可用（junction 上
    ``os.path.islink`` 为 False，不能用它判断），返回值带 ``\\\\?\\``
    前缀，交给 :func:`clean_link_target` 剥掉。目标路径同样过
    :func:`_safe_name`，避免孤立代理项进快照。
    """
    try:
        return _safe_name(clean_link_target(os.readlink(path)))
    except (OSError, ValueError):
        return ""


def _child_rel(parent_rel: str, name: str) -> str:
    """拼出子项的相对路径。根（parent_rel == ""）的子项即其名字。"""
    return name if parent_rel == "" else parent_rel + os.sep + name


def query_free_size(path: str) -> int:
    """查询 ``path`` 所在盘的剩余空间（字节）。失败返回 0。

    供扫描入口在 ``scanned_at`` 附近调用，把结果写入 ``SnapshotMeta.free_size``。
    底层委托 :func:`core.fs_paths.query_free_bytes`。
    """
    from .fs_paths import query_free_bytes

    free = query_free_bytes(path)
    return int(free) if free is not None else 0


class _Scan:
    """一次并行扫描的共享状态与线程协调。"""

    def __init__(
        self,
        meta: SnapshotMeta,
        *,
        follow_symlinks: bool,
        cancel: CancelCheck | None,
        workers: int,
        on_link: LinkCallback | None = None,
    ) -> None:
        self.meta = meta
        # 是否允许跟随硬链接走下去，默认是否
        self.follow = follow_symlinks
        self.cancel = cancel or (lambda: False)
        self.workers = workers
        self.on_link = on_link

        self._id_lock = threading.Lock()
        self._next_id = 2  # 1 号留给根
        self.tasks: queue.SimpleQueue = queue.SimpleQueue()
        self.rows: queue.SimpleQueue = queue.SimpleQueue()
        self.tree_lock = threading.Lock()
        self.stop = threading.Event()      # 取消/出错时让 worker 尽快收工
        self.current = ""                  # 最近在扫的目录（进度显示，弱一致即可）
        self.errors: list[BaseException] = []
        # worker 侧已发现的文件数（枚举完成即计，不依赖写库速度）
        self.files_found = 0

    def _alloc_id_range(self, count: int) -> int:
        """按目录一次性精确领取 ``count`` 个连续行 ID，返回起始编号。

        父目录入队前已完成领号，子目录枚举结束后再统一向单调递增计数器申领
        所需 exact 长度，因此全局严格保证父目录 ID 小于全部子项 ID，既避免
        跨目录预领造成的编号倒置与空号虚高，又将锁竞争保持在每目录一次。
        """
        with self._id_lock:
            lo = self._next_id
            self._next_id = lo + count
            return lo

    # ---- worker 侧 ------------------------------------------------------

    def worker_loop(self) -> None:
        """worker 线程体：本地深度优先接力首个子目录，空闲时再从共享队列取任务。"""
        node: _DirNode | None = None
        while True:
            if node is None:
                node = self.tasks.get()
            if node is _TASK_DONE or self.stop.is_set():
                return
            try:
                node = self._process_dir(node)
            except BaseException as exc:  # noqa: BLE001 - 记录后让主线程决定
                self.errors.append(exc)
                self.stop.set()
                self.rows.put(_ROWS_DONE)  # 唤醒写入线程去处理错误
                return

    def _process_dir(self, node: _DirNode) -> _DirNode | None:
        """枚举一个目录：按目录精确领号，文件行批量入队，子目录首个本地接力。"""
        self.current = node.rel or self.meta.root

        raw_subdirs: list[tuple[str, str, int]] = []
        raw_reparse_dirs: list[tuple[str, int, int, str]] = []
        raw_files: list[tuple[str, int, int, int, str]] = []
        files_size = 0
        parent_id = node.id
        node_rel = node.rel
        follow = self.follow
        on_link = self.on_link
        is_nt = _IS_NT
        s_isdir = stat.S_ISDIR
        sep = os.sep

        try:
            scan_it = os.scandir(node.abspath)
        except (PermissionError, OSError):
            # 整个目录无法读取：记为跳过。目录行仍会以 acc=0 产出。
            with self.tree_lock:
                self.meta.skipped.append(node_rel)
                self._finish_enumeration(node, [], files_size, 0)
            return None

        with scan_it:
            while True:
                try:
                    entry = next(scan_it)
                except StopIteration:
                    break
                except OSError:
                    # 迭代过程中出错（如目录内容变动），停止读取该目录。
                    break

                # 存储与展示用的名字先净化；entry.path 保持原样供系统调用。
                raw_name = entry.name
                name = raw_name if raw_name.isascii() else _safe_name(raw_name)

                try:
                    # 每项一次 stat：权限/类型/大小/mtime 一并拿到内存再分支。
                    st = entry.stat(follow_symlinks=False)
                    if is_nt:
                        tag = st.st_reparse_tag or 0
                        attrs = st.st_file_attributes
                    else:
                        tag = _reparse_tag(st)
                        attrs = int(getattr(st, "st_file_attributes", 0))
                    # 目录判定：S_ISDIR 之外再认 FILE_ATTRIBUTE_DIRECTORY。
                    is_dir = s_isdir(st.st_mode) or bool(attrs & 0x10)
                    descend = is_dir and (follow or not tag)
                except OSError:
                    descend = False
                    is_dir = False
                    tag = 0
                    st = None  # type: ignore[assignment]

                if descend:
                    try:
                        dir_mtime = int(st.st_mtime)
                    except (OSError, AttributeError):
                        dir_mtime = 0
                    raw_subdirs.append((name, entry.path, dir_mtime))
                else:
                    # 链接项要多读一次目标；普通项零开销，遍历出来的绝大多数是普通项。
                    link_target = _link_target(entry.path) if tag else ""
                    if tag and on_link is not None:
                        on_link(
                            name if node_rel == "" else node_rel + sep + name,
                            tag,
                            link_target,
                        )
                    if is_dir:
                        # 不深入的目录 = 重解析点（junction / 符号链接 / 其它）。
                        try:
                            dir_mtime = int(st.st_mtime)
                        except (OSError, AttributeError):
                            dir_mtime = 0
                        raw_reparse_dirs.append((name, dir_mtime, tag, link_target))
                    else:
                        # 文件、或不深入的符号链接/重解析点文件：取自身大小。
                        try:
                            size = st.st_size
                            mtime = int(st.st_mtime)
                        except (OSError, ValueError, AttributeError):
                            size, mtime = 0, 0
                        raw_files.append((name, size, mtime, tag, link_target))
                        files_size += size

        subdirs: list[_DirNode] = []
        reparse_dirs: list[tuple] = []
        file_batch: list[tuple] = []
        total_entries = len(raw_subdirs) + len(raw_reparse_dirs) + len(raw_files)
        if total_entries:
            eid = self._alloc_id_range(total_entries)
            for name, abspath, dir_mtime in raw_subdirs:
                subdirs.append(
                    _DirNode(
                        id=eid,
                        parent=node,
                        name=name,
                        rel=name if node_rel == "" else node_rel + sep + name,
                        abspath=abspath,
                        mtime=dir_mtime,
                    )
                )
                eid += 1
            for name, dir_mtime, tag, link_target in raw_reparse_dirs:
                reparse_dirs.append(
                    (eid, parent_id, name, 0, 1, dir_mtime, tag, link_target, None)
                )
                eid += 1
            for name, size, mtime, tag, link_target in raw_files:
                file_batch.append(
                    (eid, parent_id, name, size, 0, mtime, tag, link_target, None)
                )
                eid += 1

        # 文件批与重解析点目录批在进入树锁之前先行入队，确保永远排在 _ROWS_DONE 之前
        n_files = len(file_batch)
        if n_files:
            self.rows.put(file_batch)
        if reparse_dirs:
            self.rows.put((_REPARSE_DIR, reparse_dirs))

        with self.tree_lock:
            self._finish_enumeration(node, subdirs, files_size, n_files)
        # 枚举完再分派子目录：首个由当前线程本地接力，其余放入共享队列供并发消费。
        if not subdirs:
            return None
        if len(subdirs) > 1:
            tasks_put = self.tasks.put
            for child in subdirs[1:]:
                tasks_put(child)
        return subdirs[0]

    def _finish_enumeration(
        self,
        node: _DirNode,
        subdirs: list[_DirNode],
        files_size: int,
        n_files: int,
    ) -> None:
        """（须持 tree_lock）标记枚举完成，若无未完成子目录则触发完成传播。"""
        if n_files:
            self.files_found += n_files
        node.acc += files_size
        node.pending = len(subdirs)
        node.enumerated = True
        if node.pending == 0:
            self._complete(node)

    def _complete(self, node: _DirNode) -> None:
        """（须持 tree_lock）目录完成：合并连续完成的祖先目录一次入队，循环代替递归。"""
        completed: list[tuple] = []
        root_done = False
        while True:
            parent = node.parent
            completed.append(
                (
                    node.id,
                    parent.id if parent is not None else None,
                    node.name,
                    node.acc,
                    1,
                    node.mtime,
                    0,
                    "",
                    None,
                )
            )
            if parent is None:
                self.meta.total_size = node.acc
                root_done = True
                break
            parent.acc += node.acc
            parent.pending -= 1
            if not (parent.enumerated and parent.pending == 0):
                break
            node = parent
        if completed:
            self.rows.put((_DIR_BATCH, completed))
        if root_done:
            # 根完成 = 全部完成。_ROWS_DONE 在持锁时紧随目录批投放，保证绝对在队尾。
            self.rows.put(_ROWS_DONE)

    # ---- 写入侧（调用方线程）--------------------------------------------

    def drain_rows(
        self, writer: SnapshotWriter, progress: ProgressCallback | None
    ) -> None:
        """把行队列写入快照，直到收到结束标记。兼管进度回报与取消检查。

        进度数字优先用 worker 已发现的文件数（``files_found``），与磁盘枚举
        同步；写库仍单独累计 ``meta.file_count``。按时间节流推送，避免
        evaluate_js 过频，也避免「每 N 条才跳一次」造成的前慢后跳。

        Raises:
            ScanCancelled: 调用方请求取消。
            Exception: worker 线程内抛出的异常在此重新抛出。
        """
        last_prog_t = 0.0

        def _maybe_progress(*, force: bool = False) -> None:
            nonlocal last_prog_t
            if progress is None:
                return
            now = time.perf_counter()
            if not force and now - last_prog_t < _PROGRESS_MIN_INTERVAL:
                return
            n = max(self.files_found, self.meta.file_count)
            last_prog_t = now
            progress(n, self.current)

        while True:
            if self.cancel():
                self._shutdown_workers()
                raise ScanCancelled()
            try:
                item = self.rows.get(timeout=0.1)
            except queue.Empty:
                # 空转也推进度：worker 可能在扫大目录尚未 put 行
                _maybe_progress()
                continue
            if item is _ROWS_DONE:
                if self.errors:
                    self._shutdown_workers()
                    raise self.errors[0]
                self._shutdown_workers()
                if progress is not None:
                    progress(max(self.meta.file_count, self.files_found), self.current)
                return
            if isinstance(item, list):
                # 文件批：条数即文件数，不必再逐条看 is_dir
                writer.add_rows(item)
                self.meta.file_count += len(item)
            elif isinstance(item, tuple) and item:
                tag_kind = item[0]
                if tag_kind is _DIR_BATCH:
                    dirs_done = item[1]
                    writer.add_rows(dirs_done)
                    self.meta.dir_count += len(dirs_done)
                elif tag_kind is _REPARSE_DIR:
                    rows_rp = item[1]
                    if isinstance(rows_rp, list):
                        writer.add_rows(rows_rp)
                        self.meta.dir_count += len(rows_rp)
                    else:
                        writer.add_row(rows_rp)
                        self.meta.dir_count += 1
                    continue
                else:
                    writer.add_row(item)
                    if not item[4]:
                        self.meta.file_count += 1
            else:
                writer.add_row(item)
                if not item.is_dir:
                    self.meta.file_count += 1
            _maybe_progress()

    def _shutdown_workers(self) -> None:
        """通知所有 worker 退出（幂等）。"""
        self.stop.set()
        for _ in range(self.workers):
            self.tasks.put(_TASK_DONE)


def scan_to_snapshot(
    root: str,
    db_path: str,
    *,
    follow_symlinks: bool = False,
    progress: ProgressCallback | None = None,
    cancel: CancelCheck | None = None,
    now: float | None = None,
    workers: int | None = None,
    mft_procs: int | None = None,
    mft_read: int | None = None,
    timer: object | None = None,
    on_link: LinkCallback | None = None,
    no_mft: bool = False,
    trigger_kind: str = "",
    schedule_run_id: int | None = None,
) -> SnapshotMeta:
    """并行扫描 ``root``；给了 ``db_path`` 就写快照文件，没给就只扫描。

    这是扫描的主入口：多线程遍历 + 流式写库 + 生成 meta 一步到位。
    调用方线程充当唯一写入者，worker 线程只做目录枚举（I/O 密集，
    scandir 释放 GIL，可真并行）。

    Args:
        root: 要扫描的根目录（绝对路径）。
        db_path: 输出快照文件路径（已存在会被覆盖）；传 ``None`` 表示
            不生成快照，只把盘扫一遍并把统计值与 ``on_link`` 交回去。
        follow_symlinks: 是否跟随符号链接/重解析点（默认 False）。
        progress: 进度回调 ``(已扫文件数, 当前目录)``。
        cancel: 取消检查，返回 True 时中止并抛 :class:`ScanCancelled`。
        now: 覆盖「扫描时间戳」，仅用于测试；默认取当前时间。
        workers: worker 线程数；默认 ``max(1, cpu 核数)``。应用层可用盘类型启发式默认。
        timer: 可选分段计时器（开发用，见 :mod:`core.timing_probe`）；
            生产路径传 ``None`` 即可。
        on_link: 每遇到一个被记成链接的项就调一次
            ``on_link(相对扫描根的路径, 重解析点标签, 原始目标)``。
            在 worker 线程里调用，可能并发。
        no_mft: 为 True 时完全不尝试快速解析，直接走目录遍历。
            用于打包环境下展开目录已不可读时主动降级，避免新启动的
            解析进程读不到标准库。

    Returns:
        本次扫描的 :class:`SnapshotMeta`。

    Raises:
        FileNotFoundError: ``root`` 不存在。
        NotADirectoryError: ``root`` 不是目录。
        ScanCancelled: 被取消（此时快照文件不完整，应丢弃）。
    """
    # 计时接口：有则用，无则空操作（避免到处 if timer）。
    _mark = getattr(timer, "mark", None)
    _span_start = getattr(timer, "span_start", None)
    _span_end = getattr(timer, "span_end", None)
    _set_meta = getattr(timer, "set_meta", None)

    if not os.path.exists(root):
        raise FileNotFoundError(
            t(f"扫描目标不存在：{root}", f"Scan target does not exist: {root}")
        )
    if not os.path.isdir(root):
        raise NotADirectoryError(
            t(f"扫描目标不是目录：{root}", f"Scan target is not a folder: {root}")
        )

    workers = workers or max(1, os.cpu_count() or 1)

    # 盘符根 + NTFS + use_mft（默认开）：尝试 MFT，失败回退目录遍历。
    # 解析线程数由 mft.parallel 按核数/记录量自推导，不传扫描线程数。
    if not follow_symlinks and not no_mft:
        try:
            from .mft import MftUnavailable, is_mft_eligible, scan_mft_to_snapshot
        except ImportError:
            is_mft_eligible = None  # type: ignore[assignment]
        else:
            if is_mft_eligible(root):
                try:
                    if _mark:
                        _mark("mft_try")
                    return scan_mft_to_snapshot(
                        root,
                        db_path,
                        follow_symlinks=follow_symlinks,
                        progress=progress,
                        cancel=cancel,
                        now=now,
                        timer=timer,
                        on_link=on_link,
                        workers=mft_procs,
                        read_threads=mft_read,
                        trigger_kind=trigger_kind,
                        schedule_run_id=schedule_run_id,
                    )
                except MftUnavailable as exc:
                    if _mark:
                        _mark("mft_fallback")
                    applog.info(
                        "MFT scan unavailable; falling back to directory walk"
                        f" | reason={type(exc).__name__}"
                        f" | detail={exc}"
                    )
                # ScanCancelled 等向上抛
    t_walk0 = time.perf_counter()
    applog.debug(
        f"directory walk started | root={root} | workers={workers} | follow_symlinks={follow_symlinks}"
    )
    meta = SnapshotMeta(
        root=os.path.abspath(root),
        scanned_at=now or time.time(),
        trigger_kind=str(trigger_kind or "").strip(),
        schedule_run_id=parse_schedule_run_id(schedule_run_id),
        scan_mode="walk",
    )
    meta.free_size = query_free_size(root)
    if progress is not None:
        progress(0, meta.root)

    root_abs = _long_path(root)
    try:
        root_mtime = int(os.stat(root_abs).st_mtime)
    except OSError:
        root_mtime = 0

    scan = _Scan(
        meta,
        follow_symlinks=follow_symlinks,
        cancel=cancel,
        workers=workers,
        on_link=on_link,
    )
    scan.tasks.put(
        _DirNode(
            id=1, parent=None, name="", rel="", abspath=root_abs, mtime=root_mtime
        )
    )

    threads = [
        threading.Thread(target=scan.worker_loop, daemon=True, name=f"scan-{i}")
        for i in range(workers)
    ]
    for th in threads:
        th.start()

    if _mark:
        _mark("workers_started")
    # ``db_path`` 为 None 时不落盘：只要结果不要快照的调用方用不写文件的
    # 写入端，扫描主流程不为它分叉。
    if db_path is None:
        writer_ctx = NullWriter()
    else:
        writer_ctx = SnapshotWriter(db_path, root=meta.root)
    try:
        with writer_ctx as writer:
            if _span_start:
                _span_start("drain_rows")
            try:
                scan.drain_rows(writer, progress)
            finally:
                if _span_end:
                    _span_end("drain_rows")
            if _mark:
                _mark("drain_done")
            if progress is not None:
                progress(
                    meta.file_count,
                    t("正在汇总目录", "Aggregating folders"),
                )
            if _span_start:
                _span_start("finalize")
            try:
                if progress is not None and db_path is not None:
                    progress(
                        meta.file_count,
                        t("正在建立索引", "Building index"),
                    )
                writer.finalize(meta)
            finally:
                if _span_end:
                    _span_end("finalize")
            if _mark:
                _mark("finalize_done")
    finally:
        # 正常结束/取消/出错都确保 worker 收到退出标记，不留孤儿线程。
        scan._shutdown_workers()

    meta.walk_s = round(max(0.0, time.perf_counter() - t_walk0), 3)
    applog.debug(
        "directory walk finished"
        f" | root={meta.root} | workers={workers} | files={meta.file_count}"
        f" | dirs={meta.dir_count} | skipped={len(meta.skipped)}"
        f" | walk_s={meta.walk_s:.3f}"
    )
    if _set_meta:
        _set_meta(
            file_count=meta.file_count,
            dir_count=meta.dir_count,
            total_size=meta.total_size,
            skipped_count=len(meta.skipped),
            workers=workers,
        )
    return meta
