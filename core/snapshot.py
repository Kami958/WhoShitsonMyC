"""SQLite 快照的读写。

一份快照 = 一个 ``.db`` 文件，含两张表：

- ``entries(id, parent_id, name, size, is_dir, mtime[, reparse_tag[, link_target]])``：
  每个文件/目录一行，**邻接表**结构——只存本段名字与父行 id，不存完整
  路径（v3 起，体积约为存完整路径方案的 1/5）。根目录 id 固定为 1、
  ``parent_id`` 为 NULL。v4 起新增 ``reparse_tag`` 列，v5 起新增
  ``link_target`` 列。
- ``meta(key, value)``：键值对形式的元信息（root、时间、计数、skipped 列表、版本号）。

**版本分派**：写入侧一律写当前版本（v5）；读取侧按 meta 里的
``format_version`` 选列清单（:func:`entry_columns`），旧快照缺的列
（v3 无 ``reparse_tag``、v4 无 ``link_target``）读出为默认值，仍可读取、对比。

写入侧（:class:`SnapshotWriter`）针对「百万级记录一次性写入」做了性能调优：
关闭同步、日志走内存、分批 ``executemany``、**索引最后一次性建立**。
读取侧提供 meta 读取、版本校验，以及按 ``parent_id`` 懒加载子节点。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from typing import NamedTuple

from .i18n import t
from .models import (
    SNAPSHOT_FORMAT_VERSION,
    Entry,
    SnapshotMeta,
    parse_schedule_run_id,
)

# 每积累这么多条 entry 就 flush 一次到数据库，兼顾写入速度与内存占用。
_BATCH_SIZE = 20_000

_INSERT_ENTRY_SQL = (
    "INSERT INTO entries"
    " (id, parent_id, name, size, is_dir, mtime, reparse_tag,"
    " link_target, actual_size)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
)

# 各版本 entries 表的 SELECT 列清单。v4 起含 reparse_tag，v5 起含 link_target。
# 解析器按快照 format_version 分派：读旧快照不带新列，读出的新字段补默认值。
# 列清单：所有版本统一返回九列，旧版本缺的列用 NULL 字面量补在尾部。
# 好处是读取侧不用再逐行判断“这一行缺哪几格”，固定元数解包即可；
# 补 NULL 而非 0 是因为 0 会被当成真实数字（文件确实占 0 字节），
# 而 NULL 能如实表达“这份旧快照根本没记这一格”。
_ENTRY_COLS_V3 = "id, parent_id, name, size, is_dir, mtime, NULL, NULL, NULL"
_ENTRY_COLS_V4 = (
    "id, parent_id, name, size, is_dir, mtime, reparse_tag, NULL, NULL"
)
_ENTRY_COLS_V5 = (
    "id, parent_id, name, size, is_dir, mtime, reparse_tag, link_target, NULL"
)
_ENTRY_COLS_V6 = (
    "id, parent_id, name, size, is_dir, mtime, reparse_tag, link_target,"
    " actual_size"
)

# 反链查询（哪些链接指向某个目录）要在快照里按链接目标找行。这类行只占全部
# 条目很小一部分（实测 F: 2.25M 条目里 0.85%），所以建成部分索引，只索引
# reparse_tag <> 0 的行，实测占 1.2-1.5MB，约为快照文件的百分之一。
# 条件写 reparse_tag <> 0 而不是两个标签的等值，是因为查询里标签是绑定参数，
# 索引条件要与查询条件文本一致才会被采用；放宽的代价是把 OneDrive 占位符这类
# 不相干的行也索引进去（C: 快照 85374 行 reparse 行里 84568 行是它）。
# 查询侧漏掉这个条件就退回整表扫描（见 core/differ.py 的 _LINK_CANDIDATE_SQL）。
LINK_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_entries_link "
    "ON entries(reparse_tag, link_target) WHERE reparse_tag <> 0"
)


def entry_columns(version: int) -> str:
    """按快照格式版本返回 entries 表 SELECT 列清单。

    这是读取侧的**统一解析分派**：任何读 entries 的 SQL 都用它选列。
    所有版本都返回九列，顺序固定：id、parent_id、name、size、is_dir、
    mtime、reparse_tag、link_target、actual_size。旧版本缺的尾部列由
    查询语句直接给出 NULL 字面量，所以调用方拿到的行宽永远一致。

    不能拿这个字符串拼排序或筛选条件：补上的那几列是字面量，不是真列，
    按它们排序会变成“全部相等”。
    """
    v = int(version)
    if v >= 6:
        return _ENTRY_COLS_V6
    if v >= 5:
        return _ENTRY_COLS_V5
    if v >= 4:
        return _ENTRY_COLS_V4
    return _ENTRY_COLS_V3


class EntryRow(NamedTuple):
    """写入缓冲的一行，字段顺序与 SQLite ``entries`` 表完全一致。

    为什么不用 :class:`Entry`（dataclass）做热路径：
    - 扫描百万级条目时，少一次对象构造与属性拆箱
    - ``NamedTuple`` 仍是 tuple，可直接交给 ``executemany``，无需再转

    字段含义与 :class:`Entry` 对齐；``is_dir`` 用整数 0/1 以匹配表列类型。
    构造请用 :meth:`file` / :meth:`directory` / :meth:`from_entry`，避免手写 0/1。
    """

    id: int
    parent_id: int | None
    name: str
    size: int
    is_dir: int  # 0=文件，1=目录（与 entries.is_dir 列一致）
    mtime: int = 0
    reparse_tag: int = 0  # Windows 重解析点标签；0=普通项，非 0=链接
    link_target: str = ""  # 链接指向的真实路径；非链接为空串
    actual_size: int | None = None  # 实际占用字节数；None=没采到，0=确实占 0

    @staticmethod
    def file(
        id: int,
        parent_id: int | None,
        name: str,
        size: int,
        mtime: int = 0,
        reparse_tag: int = 0,
        link_target: str = "",
        actual_size: int | None = None,
    ) -> EntryRow:
        """构造文件行（``is_dir=0``）。"""
        return EntryRow(
            id, parent_id, name, size, 0, mtime, reparse_tag, link_target,
            actual_size,
        )

    @staticmethod
    def directory(
        id: int,
        parent_id: int | None,
        name: str,
        size: int,
        mtime: int = 0,
        reparse_tag: int = 0,
        link_target: str = "",
        actual_size: int | None = None,
    ) -> EntryRow:
        """构造目录行（``is_dir=1``）。"""
        return EntryRow(
            id, parent_id, name, size, 1, mtime, reparse_tag, link_target,
            actual_size,
        )

    @staticmethod
    def from_entry(entry: Entry) -> EntryRow:
        """从领域模型 :class:`Entry` 转换（测试 / MFT 等非热路径）。"""
        return EntryRow(
            entry.id,
            entry.parent_id,
            entry.name,
            entry.size,
            1 if entry.is_dir else 0,
            entry.mtime,
            entry.reparse_tag,
            entry.link_target,
            entry.actual_size,
        )


class SnapshotError(Exception):
    """快照读写相关错误（文件损坏、版本不符等）。"""


class SnapshotWriter:
    """把扫描产生的行流式写入一个新的快照 ``.db`` 文件。

    热路径优先用 :meth:`add_row` / :meth:`add_rows`（:class:`EntryRow`）；
    :meth:`add` / :meth:`add_many` 仍接受 :class:`Entry`，供测试与其它路径。

    典型用法::

        with SnapshotWriter(db_path, root="C:\\\\") as writer:
            writer.add_rows(file_rows)
            writer.add_row(dir_row)
            writer.finalize(meta)

    写入期间应用了激进的 PRAGMA（``synchronous=OFF`` 等）以提速——
    因为快照是「一次写成、可重建」的临时数据，写到一半崩溃直接重扫即可，
    无需保证掉电安全。
    """

    def __init__(self, db_path: str, root: str) -> None:
        """打开（覆盖）目标文件并建表。

        Args:
            db_path: 目标快照文件路径。若已存在会被覆盖。
            root: 扫描根的绝对路径，仅用于记录，实际写入在 finalize。
        """
        self.db_path = db_path
        self.root = root
        self._buffer: list[EntryRow] = []
        # check_same_thread=False：MFT 路径可用独立写线程 drain 队列
        # （与 scandir「单线程写库」不同；所有公开方法仍须外部串行或单写线程）
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._configure_for_fast_write()
        self._create_schema()

    def _configure_for_fast_write(self) -> None:
        """设置加速写入的 PRAGMA（16KB 大页 + 64MB 缓存，须在建表前生效）。"""
        cur = self._conn.cursor()
        cur.execute("PRAGMA page_size = 16384")
        cur.execute("PRAGMA cache_size = -65536")
        cur.execute("PRAGMA synchronous = OFF")
        # OFF 比 MEMORY 少一点日志开销；快照可重建，不必掉电安全
        cur.execute("PRAGMA journal_mode = OFF")
        cur.execute("PRAGMA temp_store = MEMORY")
        cur.execute("PRAGMA locking_mode = EXCLUSIVE")
        self._conn.commit()

    def _create_schema(self) -> None:
        """建表（此时**不建索引**，索引留到 finalize 一次性建立）。"""
        cur = self._conn.cursor()
        cur.execute("DROP TABLE IF EXISTS entries")
        cur.execute("DROP TABLE IF EXISTS meta")
        cur.execute(
            "CREATE TABLE entries ("
            "  id INTEGER PRIMARY KEY,"
            "  parent_id INTEGER,"
            "  name TEXT NOT NULL,"
            "  size INTEGER NOT NULL,"
            "  is_dir INTEGER NOT NULL,"
            "  mtime INTEGER NOT NULL DEFAULT 0,"
            "  reparse_tag INTEGER NOT NULL DEFAULT 0,"
            "  link_target TEXT NOT NULL DEFAULT '',"
            # 可空且无默认值：没采到记 NULL，与「占用 0 字节」严格区分
            "  actual_size INTEGER"
            ")"
        )
        cur.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        self._conn.commit()

    def add_row(self, row: EntryRow) -> None:
        """缓冲一行 :class:`EntryRow`，满批则 flush。"""
        self._buffer.append(row)
        if len(self._buffer) >= _BATCH_SIZE:
            self._flush()

    def add_rows(self, rows: list[EntryRow] | tuple[EntryRow, ...]) -> None:
        """批量缓冲多行（扫描热路径：按目录或按批提交）。

        当内部缓冲为空且传入刚好满批或超批时，直接交给 ``executemany``，
        免去整批搬移与列表头部删除开销。
        """
        if not rows:
            return
        buf = self._buffer
        n_rows = len(rows)
        if not buf and n_rows >= _BATCH_SIZE:
            if n_rows == _BATCH_SIZE:
                self._conn.executemany(_INSERT_ENTRY_SQL, rows)
                return
            pos = 0
            while pos + _BATCH_SIZE <= n_rows:
                self._conn.executemany(
                    _INSERT_ENTRY_SQL, rows[pos : pos + _BATCH_SIZE]
                )
                pos += _BATCH_SIZE
            if pos < n_rows:
                buf.extend(rows[pos:])
            return
        buf.extend(rows)
        if len(buf) >= _BATCH_SIZE:
            n_buf = len(buf)
            pos = 0
            while pos + _BATCH_SIZE <= n_buf:
                self._conn.executemany(
                    _INSERT_ENTRY_SQL, buf[pos : pos + _BATCH_SIZE]
                )
                pos += _BATCH_SIZE
            if pos == n_buf:
                buf.clear()
            else:
                self._buffer = buf[pos:]

    def add(self, entry: Entry) -> None:
        """缓冲一条 :class:`Entry`（测试 / MFT 等兼容路径）。"""
        self.add_row(EntryRow.from_entry(entry))

    def add_many(self, entries: list[Entry] | tuple[Entry, ...]) -> None:
        """批量缓冲多条 :class:`Entry`（内部转为 :class:`EntryRow`）。"""
        if not entries:
            return
        self.add_rows([EntryRow.from_entry(e) for e in entries])

    def _flush(self) -> None:
        """把缓冲区批量写入数据库。"""
        if not self._buffer:
            return
        self._conn.executemany(_INSERT_ENTRY_SQL, self._buffer)
        self._buffer.clear()

    def finalize(self, meta: SnapshotMeta) -> None:
        """写完剩余缓冲、写入 meta、建立索引并提交。

        Args:
            meta: 本次扫描的元信息。其 ``root`` 会以本 writer 的 root 为准。
        """
        self._flush()
        meta.root = self.root
        self._write_meta(meta)
        # 数据写完后一次性建索引，避免逐条插入时维护索引的开销。
        # 只需 parent_id 一个索引（按父查子是唯一的查询模式）。
        cur = self._conn.cursor()
        cur.execute("CREATE INDEX idx_entries_parent ON entries(parent_id)")
        cur.execute(LINK_INDEX_SQL)
        self._conn.commit()

    def _write_meta(self, meta: SnapshotMeta) -> None:
        """把 meta 各字段写入 key-value 表。"""
        rows = {
            "root": meta.root,
            "scanned_at": repr(meta.scanned_at),
            "total_size": str(meta.total_size),
            "file_count": str(meta.file_count),
            "dir_count": str(meta.dir_count),
            "skipped": json.dumps(meta.skipped, ensure_ascii=False),
            "format_version": str(meta.format_version),
            "note": (meta.note or "").strip(),
            "free_size": str(meta.free_size),
            "actual_size_total": str(meta.actual_size_total),
            "actual_size_recorded": "1" if meta.actual_size_recorded else "0",
            "actual_size_unrecorded": str(meta.actual_size_unrecorded),
            "trigger_kind": (meta.trigger_kind or "").strip(),
            "schedule_run_id": (
                str(parse_schedule_run_id(meta.schedule_run_id))
                if parse_schedule_run_id(meta.schedule_run_id) is not None
                else ""
            ),
        }
        self._conn.executemany(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            list(rows.items()),
        )

    def close(self) -> None:
        """关闭连接（不提交未 finalize 的数据）。"""
        if self._conn is not None:
            self._conn.close()
            self._conn = None  # type: ignore[assignment]

    def __enter__(self) -> "SnapshotWriter":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


class NullWriter:
    """不落盘的写入端：把扫描产出的行接住丢掉。

    接口与 :class:`SnapshotWriter` 一样，扫描主流程不为「要不要落盘」分叉：
    行照常从 worker 流过来，进度、文件数、目录数、总大小照常统计，只是不
    写任何文件。反查链接的扫盘模式用它——只为一个结果把整盘写进临时库再
    回头查一遍，白白占着磁盘和内存，磁盘写满时还会直接失败。
    """

    def add_row(self, row: EntryRow) -> None:
        """接住一条行，丢掉。"""
        return None

    def add_rows(self, rows: list[EntryRow] | tuple[EntryRow, ...]) -> None:
        """接住一批行，丢掉。"""
        return None

    def finalize(self, meta: SnapshotMeta) -> None:
        """什么都不写。统计值由扫描主流程算好放在 ``meta`` 里。"""
        return None

    def close(self) -> None:
        """没有连接要关。"""
        return None

    def __enter__(self) -> "NullWriter":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


def read_meta(db_path: str) -> SnapshotMeta:
    """读取快照的元信息并校验格式版本。

    Args:
        db_path: 快照文件路径。

    Returns:
        解析后的 :class:`SnapshotMeta`。

    Raises:
        SnapshotError: 文件无法打开、缺少 meta，或格式版本不受支持。
    """
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error as exc:  # pragma: no cover - 依赖文件系统
        raise SnapshotError(
            t(f"无法打开快照文件：{db_path}（{exc}）",
              f"Cannot open snapshot file: {db_path} ({exc})")
        ) from exc
    try:
        try:
            rows = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        except sqlite3.Error as exc:
            raise SnapshotError(
                t(f"快照文件损坏或格式不对：{db_path}（{exc}）",
                  f"Snapshot file is corrupt or has an unexpected format: {db_path} ({exc})")
            ) from exc

        if not rows:
            raise SnapshotError(
                t(f"快照缺少元信息：{db_path}",
                  f"Snapshot is missing metadata: {db_path}")
            )

        # 版本号与 open_readonly 同源：以 entries 表的实际列为准，表结构
        # 不可识别时才退回 meta 的声明。但「声明比程序还新」必须先拒：
        # 表结构里多出来的新列我们根本认不出来，不能让旧程序硬读一份更新的
        # 文件，那会得到看似正常的错误数据。
        declared = int(rows.get("format_version", "0"))
        if declared > SNAPSHOT_FORMAT_VERSION:
            raise SnapshotError(
                t(f"快照格式版本 {declared} 高于本程序支持的 "
                  f"{SNAPSHOT_FORMAT_VERSION}，请升级程序后再打开。",
                  f"Snapshot format version {declared} is newer than this app supports "
                  f"({SNAPSHOT_FORMAT_VERSION}); please update the app.")
            )
        version = _probe_version(conn) or declared
        return SnapshotMeta(
            root=rows["root"],
            scanned_at=float(rows["scanned_at"]),
            total_size=int(rows.get("total_size", "0")),
            file_count=int(rows.get("file_count", "0")),
            dir_count=int(rows.get("dir_count", "0")),
            skipped=json.loads(rows.get("skipped", "[]")),
            format_version=version,
            note=(rows.get("note") or "").strip(),
            free_size=int(rows.get("free_size", "0")),
            actual_size_total=int(rows.get("actual_size_total", "0")),
            actual_size_recorded=rows.get("actual_size_recorded", "0") == "1",
            actual_size_unrecorded=int(rows.get("actual_size_unrecorded", "0")),
            trigger_kind=(rows.get("trigger_kind") or "").strip(),
            schedule_run_id=parse_schedule_run_id(rows.get("schedule_run_id")),
        )
    finally:
        conn.close()


def write_meta_note(db_path: str, note: str) -> str:
    """把备注写入未压缩 ``.db`` 的 meta 表；返回生效文本（空=清除）。

    Raises:
        SnapshotError: 无法打开或写入。
    """
    text = (note or "").strip()
    try:
        conn = sqlite3.connect(db_path)
    except sqlite3.Error as exc:
        raise SnapshotError(
            t(f"无法打开快照文件：{db_path}（{exc}）",
              f"Cannot open snapshot file: {db_path} ({exc})")
        ) from exc
    try:
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            ("note", text),
        )
        conn.commit()
    except sqlite3.Error as exc:
        raise SnapshotError(
            t(f"写入备注失败：{db_path}（{exc}）",
              f"Failed to write note: {db_path} ({exc})")
        ) from exc
    finally:
        conn.close()
    return text


class _SnapshotConnection(sqlite3.Connection):
    """可携带快照格式版本的只读连接。

    ``sqlite3.Connection`` 原生不可挂自定义属性，故子类化并加
    ``_wmc_version``：读侧解析（:func:`entry_columns`）按它分派列清单。
    """

    _wmc_version: int = SNAPSHOT_FORMAT_VERSION


def _probe_version(conn: sqlite3.Connection) -> int:
    """从 entries 表的实际列推断格式版本，不依赖 meta。

    当快照的 meta 缺失、损坏或写得不对时，不能一律当成最新版：旧文件没有
    新增的列，按最新版选列会直接报「没有这个列」。看表里有哪些列反而可靠。
    返回 0 表示表不存在或结构不可识别，调用方仍需自己兜底。
    """
    try:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(entries)")}
    except sqlite3.Error:  # pragma: no cover - 依赖文件损坏
        return 0
    if "actual_size" in cols:
        return 6
    if "link_target" in cols:
        return 5
    if "reparse_tag" in cols:
        return 4
    # 第三版的最小列集：少了任何一列说明是更早的结构（例如按完整路径存的
    # 版本），不能当成第三版放过去，否则读到一半才报「没有某一列」，
    # 用户看到的是一句技术错误而不是「格式过旧，请重扫」。
    if {"id", "parent_id", "name", "size", "is_dir", "mtime"} <= cols:
        return 3
    return 0  # 没有 entries 表或结构不可识别，交给调用方兜底


def open_readonly(db_path: str) -> sqlite3.Connection:
    """以只读方式打开一个快照连接（供 differ 做 ATTACH 对比或查询子节点）。

    调用方负责 ``close()``。

    返回的连接携带 ``_wmc_version`` 属性（快照的 format_version）：
    读侧解析按它分派列清单，旧 v3 快照自动用 v3 列（无 ``reparse_tag``）。
    版本号一律以 entries 表的实际列为准（meta 只作记录）：meta 缺失、
    损坏或写错时，表里真实存在哪几列才是唯一可靠依据。

    ``check_same_thread=False``：pywebview 的每次 JS-API 调用都可能在
    不同线程上执行，对比会话（:class:`~core.differ.Diff`）会跨调用复用
    连接，故必须允许跨线程使用；调用方（app.Api）以锁保证同一时刻
    只有一个线程在用。
    """
    conn = sqlite3.connect(
        f"file:{db_path}?mode=ro",
        uri=True,
        check_same_thread=False,
        factory=_SnapshotConnection,
    )
    try:
        # 以 entries 表的实际列为准：meta 缺失、损坏或写错时，真实存在
        # 哪几列才是唯一可靠依据。版本号偏小时不会去查不存在的列，
        # 偏大时也不会把已有的列当成缺失而静默回落。
        # 表结构完全认不出来时退回文件里声明的版本，与读取元信息那个入口
        # 保持一致，否则同一份文件会在两处得到不同版本，徽标与读列互相矛盾。
        probed = _probe_version(conn)
        if not probed:
            declared = 0
            try:
                row = conn.execute(
                    "SELECT value FROM meta WHERE key='format_version'"
                ).fetchone()
                if row and str(row[0]).strip().isdigit():
                    declared = int(str(row[0]).strip())
            except sqlite3.Error:
                declared = 0
            probed = declared or SNAPSHOT_FORMAT_VERSION
        conn._wmc_version = probed  # type: ignore[attr-defined]
        return conn
    except Exception:
        conn.close()
        raise


def children_of(conn: sqlite3.Connection, parent_id: int | None) -> Iterator[Entry]:
    """查询某个父目录的直接子节点（懒加载下钻用）。

    v3/v4/v5 快照均支持：按连接携带的版本号选列，旧快照缺的列读出为
    默认值（``reparse_tag`` 为 0、``link_target`` 为空串）。

    Args:
        conn: 由 :func:`open_readonly` 打开的连接。
        parent_id: 父目录的行 id；``None`` 表示查根节点本身（parent_id IS NULL）。

    Yields:
        该父目录下的每个 :class:`Entry`。
    """
    cols = entry_columns(
        getattr(conn, "_wmc_version", SNAPSHOT_FORMAT_VERSION)
    )
    if parent_id is None:
        cur = conn.execute(f"SELECT {cols} FROM entries WHERE parent_id IS NULL")
    else:
        cur = conn.execute(
            f"SELECT {cols} FROM entries WHERE parent_id = ?",
            (parent_id,),
        )
    for eid, pid, name, size, is_dir, mtime, tag, target, actual in cur:
        yield Entry(
            id=eid,
            parent_id=pid,
            name=name,
            size=size,
            is_dir=bool(is_dir),
            mtime=mtime,
            reparse_tag=int(tag or 0),
            link_target=str(target or ""),
            # 旧快照这一列是查询补的 NULL，保持 None（未记录），不能变成 0
            actual_size=None if actual is None else int(actual),
        )


def write_snapshot(
    db_path: str, root: str, entries: Iterable[Entry], meta: SnapshotMeta
) -> None:
    """便捷函数：把一批 entries 一次性写成快照文件。

    主要用于测试与脚本；正式扫描走 :class:`SnapshotWriter` 的流式接口。
    """
    with SnapshotWriter(db_path, root) as writer:
        for entry in entries:
            writer.add(entry)
        writer.finalize(meta)
