"""核心数据结构定义。

这些是核心引擎在扫描、存储、对比各环节之间传递的数据契约。
全部使用 dataclass，轻量、可读、易测试。
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field


# 快照文件格式版本号。结构不兼容变更时递增，加载旧快照时用于校验。
# v2：entries 表新增 mtime 列。
# v3：邻接表结构——不再存完整路径，每行只存本段名字 + 父行 id，
#     体积缩到约 1/5；mtime 改为整数秒。
# v4：entries 表新增 reparse_tag 列。
# v5：entries 表新增 link_target 列（链接指向的真实路径）。
# v6：entries 表新增 actual_size 列（文件在磁盘上实际占用的字节数）。
#     该列可空，NULL 表示这一条没采到，与「占用 0 字节」是两回事：
#     驻留小文件的数据直接写在记录里，确实占 0 个簇，记 0；
#     旧快照没有这一列、非 MFT 路径不采集时记 NULL。
#     汇总总量与「是否采集」记在 meta，见 SnapshotMeta。
# v3/v4/v5 快照仍可读取、对比（缺的字段按默认值补），由读取侧按
# format_version 分派列清单（见 snapshot.entry_columns）。
# v1/v2 快照仍可列举，但不可对比。
SNAPSHOT_FORMAT_VERSION = 6

# Windows 重解析点标签（st_reparse_tag）——区分链接类型。
# 目录联接（mklink /J）与符号链接（mklink /D）是两种最常见的重解析点；
# 其它非零标签（OneDrive、WSL、AppX 等）归为「重解析点」。
# mklink /H 是硬链接，不是重解析点，无此标签，本程序不覆盖。
REPARSE_TAG_MOUNT_POINT = 0xA0000003
REPARSE_TAG_SYMLINK = 0xA000000C


def reparse_kind(tag: int) -> str:
    """把 reparse tag 归类为 ``junction`` / ``symlink`` / ``reparse``；非链接为 ``""``。"""
    if not tag:
        return ""
    if tag == REPARSE_TAG_MOUNT_POINT:
        return "junction"
    if tag == REPARSE_TAG_SYMLINK:
        return "symlink"
    return "reparse"


def clean_link_target(target: str) -> str:
    """去掉链接目标路径上的内核前缀，得到可显示的路径。

    ``os.readlink`` 返回 ``\\\\?\\D:\\x``，MFT 里的 SubstituteName 为
    ``\\??\\D:\\x``，两种前缀都不该给用户看。PrintName 本身没有前缀，原样返回。
    """
    s = (target or "").strip()
    if not s:
        return ""
    for prefix in ("\\??\\UNC\\", "\\\\?\\UNC\\"):
        if s.startswith(prefix):
            return "\\\\" + s[len(prefix):]
    for prefix in ("\\??\\", "\\\\?\\"):
        if s.startswith(prefix):
            return s[len(prefix):]
    return s


@dataclass(slots=True)
class Entry:
    """一条文件或目录记录（对应 SQLite ``entries`` 表的一行，邻接表结构）。

    Attributes:
        id: 行 id，扫描时分配，根目录固定为 1。
        parent_id: 父目录的行 id；根目录为 ``None``。
        name: 本段名字（如 ``a.txt``）；根目录为空字符串 ``""``。
        size: 字节数。文件为其自身大小；目录为其递归聚合总大小。
        is_dir: True=目录，False=文件。
        mtime: 最后修改时间的 Unix 时间戳（整数秒）；获取失败为 0。
        reparse_tag: Windows 重解析点标签；0=普通文件/目录，
            非 0=链接（junction / 符号链接 / 其它重解析点）。v3 旧快照无此列，恒为 0。
        link_target: 链接指向的真实路径；非链接或取不到时为空串。
            v4 及更早的快照无此列，恒为空。
        actual_size: 文件在磁盘上实际占用的字节数（按簇分配 + 压缩后的大小）。
            ``None`` 表示这一条没采到（旧快照、或本次扫描没走 MFT 路径），
            与「占用 0 字节」不同：数据直接写在记录里的驻留小文件确实占 0。
            目录行的这一项是子项累加值。v5 及更早的快照恒为 ``None``。
    """

    id: int
    parent_id: int | None
    name: str
    size: int
    is_dir: bool
    mtime: int = 0
    reparse_tag: int = 0
    link_target: str = ""
    actual_size: int | None = None


def parse_schedule_run_id(raw: object) -> int | None:
    """将快照元数据中的 schedule_run_id 规范为正整数或 None。"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    s = str(raw).strip()
    if not s:
        return None
    try:
        val = int(s)
    except ValueError:
        return None
    return val if val > 0 else None


@dataclass(slots=True)
class SnapshotMeta:
    """一份快照的元信息（对应 SQLite ``meta`` 表 / ``.dbz`` 内 ``meta.json``）。

    Attributes:
        root: 扫描根的绝对路径（如 ``C:\\`` 或 ``D:\\Games``）。
        scanned_at: 扫描完成的 Unix 时间戳（秒）。
        total_size: 根目录聚合总大小（字节）。
        file_count: 记录的文件数（不含目录）。
        dir_count: 记录的目录数。
        skipped: 扫描时因无权限或出错而跳过的目录（相对路径）列表。
            对比时用于诚实标记「一侧缺数据、不可比较」。
        format_version: 快照格式版本号。
        note: 用户备注（写在快照文件内，随文件移动/复制）。
        free_size: 扫描时该盘的剩余空间（字节）。旧快照无此字段，默认 0。
        actual_size_total: 根目录聚合的实际占用总量（字节）。
            这份快照完全没采集实际占用时恒为 0，看下一项区分。
        actual_size_recorded: 本次扫描是否采集了实际占用。
            走 MFT 且采集成功为 True；普通遍历路径、旧快照为 False。
            为 False 时界面必须回落到逻辑占用并说明原因，不能把 0 当真实占用展示。
        actual_size_unrecorded: 已采集的扫描里仍没采到的文件条数。
            采集方式本身有覆盖面限制时用它诚实披露，旧快照为 0。
    """

    root: str
    scanned_at: float
    total_size: int = 0
    file_count: int = 0
    dir_count: int = 0
    skipped: list[str] = field(default_factory=list)
    format_version: int = SNAPSHOT_FORMAT_VERSION
    note: str = ""
    free_size: int = 0
    actual_size_total: int = 0
    actual_size_recorded: bool = False
    actual_size_unrecorded: int = 0
    # 触发来源：""=手动扫描，"time"=定时计划，"free_below"=空间低于阈值
    trigger_kind: str = ""
    # 计划任务递增执行编号（对应 schedule_history.json 的 run_id）；手动/旧快照为 None
    schedule_run_id: int | None = None
    # 本次扫描运行期统计（仅内存传递，不落盘入快照库）
    scan_mode: str = ""
    mft_read_s: float = 0.0
    mft_parse_s: float = 0.0
    db_write_s: float = 0.0
    walk_s: float = 0.0


class ChangeKind(enum.Enum):
    """一个节点在两份快照之间的变化类型。"""

    GREW = "grew"          # 变大（新旧都有，size 增加）
    SHRANK = "shrank"      # 变小（新旧都有，size 减少）
    ADDED = "added"        # 新增（只在新快照有）
    REMOVED = "removed"    # 删除（只在旧快照有）
    UNCHANGED = "unchanged"  # 大小未变
    INCOMPARABLE = "incomparable"  # 不可比较（一侧因跳过而缺数据）


@dataclass(slots=True)
class DiffNode:
    """变化树中的一个节点（一个目录或文件的前后对比结果）。

    前端据此渲染树：正的 delta 显示红色「变大」，负的显示绿色「变小」。

    Attributes:
        path: 相对扫描根的路径。
        name: 用于显示的名称（path 的最后一段）。
        is_dir: 是否为目录。
        old_size: 旧快照中的大小；不存在时为 0。
        new_size: 新快照中的大小；不存在时为 0。
        delta: ``new_size - old_size``。正=变大，负=变小。
        kind: 变化类型，见 :class:`ChangeKind`。
        has_children: 是否有子节点可下钻（目录且下面有内容）。
            子节点采用懒加载，展开时才查询，故此处不内联 children。
        mtime: 该节点最后已知的修改时间戳——新快照中存在取新侧，
            否则取旧侧；v1 旧快照没有此信息，为 0。供前端按时间排序。
        reparse_tag: Windows 重解析点标签；0=普通项，非 0=链接。
        link_target: 链接指向的真实路径；非链接或快照版本过旧时为空串。
        has_link: 递归范围内是否存在链接节点（目录作「链接」筛选下钻入口）。
        has_grew: 递归范围内是否存在变大的条目。目录的大小是递归汇总的，
            一个目录整体变小并不代表下面没有变大的文件，筛「变大」时靠这个
            标记保留目录作下钻入口，否则内部有变大项的目录会被整条滤掉。
        has_shrank: 递归范围内是否存在变小的条目，与 ``has_grew`` 对称。
    """

    path: str
    name: str
    is_dir: bool
    old_size: int
    new_size: int
    delta: int
    kind: ChangeKind
    has_children: bool = False
    # 递归范围内是否存在「新增/已删除」节点。目录的大小是递归汇总的，
    # 深层文件的新增不会让目录自身 kind 变成 added；筛「新增/已删除」时
    # 靠这两个标记保留目录作为下钻入口。
    has_added: bool = False
    has_removed: bool = False
    # 递归范围内是否存在「变大/变小」条目，同样作下钻入口用。
    has_grew: bool = False
    has_shrank: bool = False
    mtime: float = 0.0
    reparse_tag: int = 0
    has_link: bool = False
    link_target: str = ""
    whitelisted: bool = False  # 路径命中删除白名单（禁止删除）

    def to_dict(self) -> dict:
        """转为可 JSON 序列化的 dict，供 pywebview 桥接传给前端。"""
        return {
            "path": self.path,
            "name": self.name,
            "is_dir": self.is_dir,
            "old_size": self.old_size,
            "new_size": self.new_size,
            "delta": self.delta,
            "kind": self.kind.value,
            "has_children": self.has_children,
            "has_added": self.has_added,
            "has_removed": self.has_removed,
            "has_grew": self.has_grew,
            "has_shrank": self.has_shrank,
            "mtime": self.mtime,
            "reparse_tag": self.reparse_tag,
            "link_kind": reparse_kind(self.reparse_tag),
            "has_link": self.has_link,
            "link_target": self.link_target,
            "whitelisted": self.whitelisted,
        }
