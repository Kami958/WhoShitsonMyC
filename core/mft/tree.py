"""把解析后的 MFT 记录建成邻接表行（根 id=1）。

热路径：
- 优先吃 :class:`~core.mft.parallel.CompactMftTable`（紧凑 meta + names），
  不还原 ``ParsedRecord``；
- 栈 DFS 分配 sid 后，用 ``parent_sid[]`` / ``acc[]`` **反向一遍**上卷目录大小，
  无需 kids 列表与后序栈（父 sid < 子 sid 由先分配再展开保证）；
- ``on_batch`` 流式写出，避免与 writer 双持整表。
"""

from __future__ import annotations

from array import array
from collections import defaultdict, deque
from collections.abc import Callable, Iterable
import itertools

from ..models import Entry
from ..snapshot import EntryRow
from .. import applog
from .parallel import (
    CompactMftTable,
    F_IN_USE,
    F_IS_DIR,
    F_NONE,
    F_REPARSE,
    META,
    META_SIZE,
)
from .pack import FoldNames
from .parse import ACTUAL_SRC_RANK, ACTUAL_SRC_SPARSE, FileNameAttr, ParsedRecord


def _src_rank(src: int) -> int:
    """这笔占用来自哪种读法，可信度多少。数值大的更可信。

    WOF 旁路流排在最高：一个文件同时有空壳主数据流和旁路流时，只有旁路流
    是真占用。普通主数据流与稀疏主数据流同分，它们不会同时出现在一处。
    """
    return ACTUAL_SRC_RANK.get(int(src), 0)

# NTFS：5 = 卷根目录
MFT_ROOT = 5

Progress = Callable[[int, str], None]
Cancel = Callable[[], bool]
OnBatch = Callable[[list[EntryRow]], None]
# 链接回调：on_link(相对扫描根的路径, 重解析点标签, 原始目标)
OnLink = Callable[[str, int, str], None]

# 流式写库时每批行数（与 SnapshotWriter 批大小同量级）
_ON_BATCH_SIZE = 20_000

# 8 字节有符号数组的取值上限。损坏的记录可能报出接近 2^64 的大小，
# 多条累加更是必溢，到了这里就夹住。
_SIZE_MAX = (1 << 63) - 1

# 单条记录能有多大：NTFS 卷上限在 256TB 量级，单文件上限 16TB，
# 4 EiB 是它们的上万倍。超过就只能是损坏值，按未采集处理。
_SIZE_LIMIT = 1 << 62

_size_warned = False


def _clamp_size(v: object) -> int:
    """单条记录的大小：负数与天文数字一律当 0。

    损坏记录可能报出接近 2^64 的大小，直接夹到上限写进快照，会变成一个
    看着合法的「8 EiB」，界面上比「未采集」更误导。这里宁可记成 0 并留
    一条日志，也不把损坏值当真实数字。
    """
    global _size_warned
    try:
        n = int(v or 0)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
    if n <= 0:
        return 0
    if n > _SIZE_LIMIT:
        if not _size_warned:
            _size_warned = True
            applog.warn(
                "MFT：记录报出的文件大小超过卷容量上限，已按未采集处理"
            )
        return 0
    return n


class MftTreeError(Exception):
    """无法从 MFT 建成树。"""


def _merge_extensions(
    parsed: list[ParsedRecord | None],
) -> dict[int, ParsedRecord]:
    by_num: dict[int, ParsedRecord] = {}
    extensions: list[ParsedRecord] = []

    for rec in parsed:
        if rec is None or not rec.in_use:
            continue
        if rec.base_record != 0 and rec.base_record != rec.number:
            extensions.append(rec)
            continue
        by_num.setdefault(rec.number, rec)

    for ext in extensions:
        base = by_num.get(ext.base_record)
        if base is None:
            continue
        if ext.file_names:
            base.file_names.extend(ext.file_names)
        # 大小跟数据流大的那条走。占用不看大小，看这笔数是从哪读来的：
        # 压缩文件的空壳主流比真实数据大，按大小选会选中空壳，
        # 而旁路流那个来源更可信。同可信度时才按「谁有值听谁」。
        if ext.data_size > base.data_size:
            base.data_size = ext.data_size
        if ext.actual_size is not None:
            if base.actual_size is None:
                base.actual_size = ext.actual_size
                base.actual_src = ext.actual_src
            elif (ext.actual_src == ACTUAL_SRC_SPARSE
                  and base.actual_src == ACTUAL_SRC_SPARSE):
                # 稀疏文件的分配散在各段，每段自己算一部分，相加才对
                base.actual_size += ext.actual_size
            elif _src_rank(ext.actual_src) > _src_rank(base.actual_src):
                base.actual_size = ext.actual_size
                base.actual_src = ext.actual_src
        if ext.mtime and not base.mtime:
            base.mtime = ext.mtime
        if ext.has_reparse:
            base.has_reparse = True
        if ext.reparse_tag and not base.reparse_tag:
            base.reparse_tag = ext.reparse_tag
        if ext.link_target and not base.link_target:
            base.link_target = ext.link_target
        if ext.is_directory:
            base.is_directory = True
    return by_num


def _name_edges(
    by_num: dict[int, ParsedRecord],
) -> dict[int, list[tuple[int, FileNameAttr]]]:
    """parent_mft → [(child_mft, file_name_attr), ...]。"""
    children: dict[int, list[tuple[int, FileNameAttr]]] = defaultdict(list)
    for num, rec in by_num.items():
        if num == MFT_ROOT:
            continue
        if not rec.file_names:
            continue
        # 跳过纯 DOS 短名（若存在 Win32 名）
        has_win = any(n.namespace in (0, 1, 3) for n in rec.file_names)
        seen: set[tuple[int, str]] = set()
        for fn in rec.file_names:
            if has_win and fn.namespace == 2:
                continue
            key = (fn.parent_ref, fn.name)
            if key in seen:
                continue
            seen.add(key)
            children[fn.parent_ref].append((num, fn))
    return children


def _build_from_base(
    *,
    root_mtime: int,
    is_dir: dict[int, bool] | list[bool] | bytearray,
    data_size: dict[int, int] | list[int],
    mtime: dict[int, int] | list[int],
    children: dict[int, list[tuple[int, str, int]]] | None = None,
    reparse_tag: dict[int, int] | list[int] | None = None,
    link_target: dict[int, str] | list[str] | None = None,
    actual_size: dict[int, int | None] | list[int] | None = None,
    follow_reparse: bool = False,
    progress: Progress | None = None,
    cancel: Cancel | None = None,
    on_batch: OnBatch | None = None,
    timer: object | None = None,
    live: list[bool] | bytearray | None = None,
    on_link: OnLink | None = None,
    child_of: "Callable[[int], Iterable[tuple[int, int | str, int]]] | None" = None,
    fold: "FoldNames | None" = None,
) -> tuple[list[EntryRow], int, int, int, int, int]:
    """共用建树：栈 DFS 分配 sid + 反向上卷 + 产出行。

    ``children[parent_mft] = [(child_mft, name, fn_real_size), ...]``

    也可以用 ``child_of(parent_mft)`` 现取子项（逐段折叠后的链表路径），
    两者传一个就行，传 ``child_of`` 时不建子项字典。

    ``is_dir`` / ``data_size`` / ``mtime`` / ``reparse_tag`` / ``link_target`` /
    ``actual_size`` 可为 dict（ParsedRecord 路径）或按 mft 号下标的平铺数组
    （紧凑路径）；数组路径须同时传 ``live``。

    ``actual_size`` 的平铺数组用 -1 表示未记录（紧凑路径），dict 用 ``None``。
    目录行的实际占用由子项累加，全部子项都未记录时保持未记录，不记成 0。

    返回 ``(rows, file_count, dir_count, total_size, total_actual_size,
    unrecorded_files)``。

    ``on_link`` 为每个带重解析点标签的行调一次，路径由记录号爬父链现算。
    """
    _ = follow_reparse  # 预留
    _span_start = getattr(timer, "span_start", None)
    _span_end = getattr(timer, "span_end", None)

    use_arr = live is not None
    if use_arr:
        assert isinstance(is_dir, (list, bytearray))
        assert isinstance(data_size, (list, array))
        assert isinstance(mtime, (list, array))
        assert isinstance(reparse_tag, (list, array))
        assert isinstance(link_target, (list, dict))
        _lt_is_dict = isinstance(link_target, dict)

        def _alive(m: int) -> bool:
            return 0 <= m < len(live) and bool(live[m])  # type: ignore[arg-type]

        def _is_dir(m: int) -> bool:
            return bool(is_dir[m])

        def _dsize(m: int) -> int:
            return int(data_size[m] or 0)

        def _mtime(m: int) -> int:
            return int(mtime[m] or 0)

        def _rtag(m: int) -> int:
            return int(reparse_tag[m] or 0)  # type: ignore[index]

        def _ltarget(m: int) -> str:
            if _lt_is_dict:
                return link_target.get(m, "")  # type: ignore[union-attr]
            return link_target[m]  # type: ignore[index]

        def _asize(m: int) -> int | None:
            if actual_size is None:
                return None
            v = actual_size[m]  # type: ignore[index]
            return None if v < 0 else int(v)
    else:
        assert isinstance(is_dir, dict)
        assert isinstance(data_size, dict)
        assert isinstance(mtime, dict)

        def _alive(m: int) -> bool:
            return m in is_dir

        def _is_dir(m: int) -> bool:
            return bool(is_dir[m])

        def _dsize(m: int) -> int:
            return data_size.get(m, 0)  # type: ignore[union-attr]

        def _mtime(m: int) -> int:
            return mtime.get(m, 0)  # type: ignore[union-attr]

        def _rtag(m: int) -> int:
            return int((reparse_tag or {}).get(m, 0))  # type: ignore[union-attr,attr-defined]

        def _ltarget(m: int) -> str:
            return str((link_target or {}).get(m, ""))  # type: ignore[union-attr,attr-defined]

        def _asize(m: int) -> int | None:
            if actual_size is None:
                return None
            v = actual_size.get(m)  # type: ignore[union-attr]
            return None if v is None else int(v)

    if _span_start:
        _span_start("mft_tree_bfs")

    # 平铺数组：下标 = sid（1..n）；0 不用
    # 动态扩容用 list。q 用栈（pop 末尾）= DFS；父 sid < 子 sid 由
    # 「先分配 sid 再展开」保证，与遍历顺序无关。
    parent_sid_arr = array("i", [0, 0])  # [0]=pad, [1]=root parent（0 表示没有父）
    name_arr: list[str] = ["", ""]
    # 逐段折叠路径下不存名字本身，只存它在文本池里的编号，输出时现切
    name_k = array("i", [-1, -1]) if fold is not None else None

    def name_of(sid: int) -> str:
        if name_k is not None:
            k = name_k[sid] if 0 <= sid < len(name_k) else -1
            return fold.name_at(k) if k >= 0 else ""
        return name_arr[sid] if sid < len(name_arr) else ""

    is_dir_arr_sid = bytearray([0, 1])
    mtime_arr_sid = array("I", [0, max(0, min(0xFFFFFFFF, int(root_mtime or 0)))])
    file_size_arr = array("q", [0, 0])
    rtag_sid_arr = array("I", [0, 0])  # 按 sid 索引（BFS 时从 mft 号查值转过来）
    # 链接目标极稀疏（全盘通常仅数百条），用稀疏字典代替全长列表省下 ~8 MB
    ltarget_sid_map: dict[int, str] = {}
    # 实际占用：-1 = 未记录。用紧凑数组，百万级条目下每条只占 8 字节。
    # 根初值也是未记录：子项全都未记录时，根不能记成 0。
    actual_sid_arr = array("q", [0, -1])

    def parent_of(sid: int) -> int | None:
        # 定长数组没有 None，用 0 当「无父」，写库时要还原成空
        p = parent_sid_arr[sid]
        return p if p > 0 else None

    next_id = 2
    primary_sid: dict[int, int] = {MFT_ROOT: 1}
    expanded: set[int] = set()
    q: list[int] = [MFT_ROOT]

    while q:
        if cancel and cancel():
            raise MftTreeError("cancelled")
        mft = q.pop()
        if mft in expanded:
            continue
        expanded.add(mft)
        p_sid = primary_sid[mft]

        for child_mft, cname, fn_real in (
            child_of(mft) if child_of is not None else children.get(mft, [])
        ):
            if not _alive(child_mft):
                continue
            c_is_dir = _is_dir(child_mft)
            if c_is_dir:
                fsize = 0
            else:
                fsize = _dsize(child_mft) or int(fn_real or 0)

            sid = next_id
            next_id += 1
            parent_sid_arr.append(p_sid)
            if name_k is not None:
                name_k.append(int(cname))
            else:
                name_arr.append(cname)
            is_dir_arr_sid.append(1 if c_is_dir else 0)
            mt_val = int(_mtime(child_mft) or 0)
            mtime_arr_sid.append(mt_val if 0 <= mt_val <= 0xFFFFFFFF else (0 if mt_val < 0 else 0xFFFFFFFF))
            file_size_arr.append(_clamp_size(fsize))
            rtag_sid_arr.append(int(_rtag(child_mft) or 0))
            lt = _ltarget(child_mft)
            if lt:
                ltarget_sid_map[sid] = lt
            a = _asize(child_mft)
            actual_sid_arr.append(-1 if a is None else _clamp_size(a))

            if c_is_dir and child_mft not in primary_sid:
                primary_sid[child_mft] = sid
                q.append(child_mft)

    primary_sid.clear()
    expanded.clear()

    if _span_end:
        _span_end("mft_tree_bfs")

    # 反向一遍原地上卷：sid 递增保证子 > 父；文件节点无子节点故值不变，省去整份副本数组
    if _span_start:
        _span_start("mft_tree_agg")
    for sid in range(next_id - 1, 0, -1):
        ps = parent_sid_arr[sid]
        if ps:
            # 损坏记录可能报出接近上限的大小，多条累加起来会撞穿 8 字节有符号数组；
            # 到了上限就夹住，至少不把整次 MFT 扫描维回目录遍历
            total = file_size_arr[ps] + file_size_arr[sid]
            file_size_arr[ps] = total if total < _SIZE_MAX else _SIZE_MAX
    total_size = file_size_arr[1] if next_id > 1 else 0
    if _span_end:
        _span_end("mft_tree_agg")

    # 实际占用单独原地上卷：未记录的条目不能当 0 参与累加，否则合计偏小且难辨认。
    # 目录初值也是未记录，第一个有值的子项进来才变成数字。
    if _span_start:
        _span_start("mft_tree_agg_actual")
    for sid in range(next_id - 1, 0, -1):
        ps = parent_sid_arr[sid]
        if not ps:
            continue
        v = actual_sid_arr[sid]
        if v < 0:
            continue
        if actual_sid_arr[ps] < 0:
            actual_sid_arr[ps] = v
        else:
            total = actual_sid_arr[ps] + v
            actual_sid_arr[ps] = total if total < _SIZE_MAX else _SIZE_MAX
    total_actual_size = actual_sid_arr[1] if next_id > 1 and actual_sid_arr[1] >= 0 else 0
    if _span_end:
        _span_end("mft_tree_agg_actual")

    if _span_start:
        _span_start("mft_tree_emit")
    file_count = 0
    dir_count = 0
    unrecorded_files = 0
    keep_all = on_batch is None
    rows: list[EntryRow] = []
    batch: list[EntryRow] = []
    batch_n = _ON_BATCH_SIZE

    for sid in range(1, next_id):
        if cancel and cancel():
            raise MftTreeError("cancelled")
        row_reparse = rtag_sid_arr[sid]
        row_ltarget = ltarget_sid_map.get(sid, "")
        if row_reparse and on_link is not None:
            on_link(
                _rel_path_of(sid, parent_sid_arr, name_of),
                int(row_reparse),
                row_ltarget,
            )
        if is_dir_arr_sid[sid]:
            dir_count += 1
            row = EntryRow.directory(
                sid,
                parent_of(sid),
                name_of(sid),
                file_size_arr[sid],
                mtime_arr_sid[sid],
                reparse_tag=row_reparse,
                link_target=row_ltarget,
                actual_size=(
                    actual_sid_arr[sid] if actual_sid_arr[sid] >= 0 else None
                ),
            )
        else:
            file_count += 1
            if actual_sid_arr[sid] < 0:
                unrecorded_files += 1
            row = EntryRow.file(
                sid,
                parent_of(sid),
                name_of(sid),
                file_size_arr[sid],
                mtime_arr_sid[sid],
                reparse_tag=row_reparse,
                link_target=row_ltarget,
                actual_size=(
                    actual_sid_arr[sid] if actual_sid_arr[sid] >= 0 else None
                ),
            )
        if keep_all:
            rows.append(row)
        else:
            batch.append(row)
            if len(batch) >= batch_n:
                on_batch(batch)
                batch = []

    if not keep_all and batch:
        on_batch(batch)

    if progress is not None:
        progress(file_count, "")

    if _span_end:
        _span_end("mft_tree_emit")

    return (
        rows,
        file_count,
        dir_count,
        total_size,
        total_actual_size,
        unrecorded_files,
    )


def _rel_path_of(num: int, parents: list[int | None], name_of: Callable[[int], str]) -> str:
    """从记录号爬到根，拼出相对扫描根的路径（``a\\b``；根目录为空串）。

    只为链接调一次，不预先为每个节点存路径：整盘几百万条记录里链接只有
    几百条，存路径反而多占一份跟节点数同量级的内存。
    名字由 ``name_of`` 现取，不要求调用方先摆成一张字符串表。
    """
    parts: list[str] = []
    cur = num
    while cur > 1:
        nm = name_of(cur)
        if nm:
            parts.append(nm)
        nxt = parents[cur] if cur < len(parents) else None
        if not nxt:
            break
        cur = nxt
    parts.reverse()
    return "\\".join(parts)


def _build_links_only_from_linked(
    *,
    n: int,
    first: array,
    nxt: array,
    child_map: array,
    real_arr: array,
    is_dir_arr: bytearray,
    data_size_arr: array,
    reparse_tag_arr: array,
    link_target_arr: dict[int, str],
    actual_size_arr: array,
    has_any_rtag: bool,
    blobs: list[bytes],
    cancel: Cancel | None,
    on_link: OnLink | None,
    timer: object | None,
) -> tuple[list[EntryRow], int, int, int, int, int]:
    """反查链接扫盘专用快路径：只展开目录骨架与重解析项，跳过普通文件建树与大小上卷。"""
    _span_start = getattr(timer, "span_start", None)
    _span_end = getattr(timer, "span_end", None)
    if _span_start:
        _span_start("mft_tree_bfs")

    dir_parent = array("i", [-1]) * n
    dir_name_k = array("i", [-1]) * n
    visited_dir = bytearray(n)
    visited_dir[MFT_ROOT] = 1

    q = deque((MFT_ROOT,))
    q_popleft = q.popleft
    q_append = q.append
    lt_get = link_target_arr.get
    need_links = on_link is not None and has_any_rtag
    pending_links: list[tuple[int, int, int, str]] = []
    pending_append = pending_links.append

    file_count = 0
    dir_count = 1
    total_size = 0
    total_actual = 0
    unrecorded_files = 0
    dirs_popped = 0

    while q:
        if cancel is not None:
            dirs_popped += 1
            if (dirs_popped & 4095) == 0 and cancel():
                raise MftTreeError("cancelled")
        mft = q_popleft()
        k = first[mft]
        while k >= 0:
            c = child_map[k]
            if is_dir_arr[c]:
                dir_count += 1
                if not visited_dir[c]:
                    visited_dir[c] = 1
                    dir_parent[c] = mft
                    dir_name_k[c] = k
                    q_append(c)
                if need_links:
                    rt = reparse_tag_arr[c]
                    if rt:
                        pending_append((mft, k, rt, lt_get(c, "")))
            else:
                file_count += 1
                fsz = data_size_arr[c]
                if fsz == 0:
                    fsz = real_arr[k]
                if fsz > 0:
                    total_size += fsz
                av = actual_size_arr[c]
                if av < 0:
                    unrecorded_files += 1
                else:
                    total_actual += av
                if need_links:
                    rt = reparse_tag_arr[c]
                    if rt:
                        pending_append((mft, k, rt, lt_get(c, "")))
            k = nxt[k]

    if _span_end:
        _span_end("mft_tree_bfs")

    if pending_links and on_link is not None:
        if _span_start:
            _span_start("mft_tree_emit")
        all_names: list[str] = []
        extend_names = all_names.extend
        for idx in range(len(blobs)):
            extend_names(blobs[idx].decode("utf-8", "replace").split("\x00"))
            blobs[idx] = b""
        blobs.clear()
        dir_rel_cache: dict[int, str] = {MFT_ROOT: ""}

        def _dir_rel(d: int) -> str:
            cached = dir_rel_cache.get(d)
            if cached is not None:
                return cached
            chain: list[int] = []
            cur = d
            while cur not in dir_rel_cache:
                chain.append(cur)
                nxt_p = dir_parent[cur]
                if nxt_p < 0 or nxt_p == cur:
                    dir_rel_cache[cur] = ""
                    break
                cur = nxt_p
            base_rel = dir_rel_cache.get(cur, "")
            for node_d in reversed(chain):
                nk = dir_name_k[node_d]
                nm = all_names[nk] if 0 <= nk < len(all_names) else ""
                base_rel = (base_rel + "\\" + nm) if (base_rel and nm) else (nm or base_rel)
                dir_rel_cache[node_d] = base_rel
            return base_rel

        for p_mft, k_idx, rt, lt in pending_links:
            if cancel is not None and cancel():
                raise MftTreeError("cancelled")
            nm = all_names[k_idx] if 0 <= k_idx < len(all_names) else ""
            prel = _dir_rel(p_mft)
            rel = (prel + "\\" + nm) if (prel and nm) else (nm or prel)
            on_link(rel, int(rt), lt)
        if _span_end:
            _span_end("mft_tree_emit")

    return [], file_count, dir_count, total_size, total_actual, unrecorded_files


def _build_fast_from_linked(
    *,
    n: int,
    m: int,
    root_mtime: int,
    work: dict,
    has_any_rtag: bool,
    blobs: list[bytes],
    progress: Progress | None,
    cancel: Cancel | None,
    on_batch: OnBatch | None,
    timer: object | None,
    on_link: OnLink | None,
    raw_tuples: bool = False,
) -> tuple[list[EntryRow], int, int, int, int, int]:
    """零闭包广度优先建树 + 单遍合并上卷 + C 级批量名字解码输出。"""
    _span_start = getattr(timer, "span_start", None)
    _span_end = getattr(timer, "span_end", None)

    if _span_start:
        _span_start("mft_tree_bfs")

    first = work.pop("first")
    nxt = work.pop("nxt")
    child_map = work.pop("child_map")
    real_arr = work.pop("real_arr")
    is_dir_arr = work.pop("is_dir_arr")
    data_size_arr = work.pop("data_size_arr")
    mtime_arr = work.pop("mtime_arr")
    reparse_tag_arr = work.pop("reparse_tag_arr")
    link_target_arr = work.pop("link_target_arr")
    actual_size_arr = work.pop("actual_size_arr")
    work.clear()

    cap = m + 2
    parent_sid_arr = array("i", [0]) * cap
    name_k_arr = array("i", [-1]) * cap
    is_dir_sid = bytearray(cap)
    is_dir_sid[1] = 1
    mtime_sid = array("I", [0]) * cap
    mtime_sid[1] = max(0, min(0xFFFFFFFF, int(root_mtime or 0)))
    size_sid = array("q", [0]) * cap
    actual_sid = array("q", [-1]) * cap
    rtag_sid_arr = array("I", [0]) * cap if has_any_rtag else None
    ltarget_sid_map: dict[int, str] = {}

    # 单张按 MFT 号下标的数组替代 primary_sid(dict) + expanded(set)
    dir_sid = array("i", [0]) * n
    dir_sid[MFT_ROOT] = 1
    # 记录全部子目录 sid（BFS 保证严格递增且父 < 子），倒序上卷跳过全部文件节点
    dir_sids = array("i")
    dir_sids_append = dir_sids.append

    q = deque((MFT_ROOT,))
    q_popleft = q.popleft
    q_append = q.append
    has_ltargets = bool(link_target_arr)
    lt_get = link_target_arr.get
    sid = 1
    dirs_popped = 0
    unrecorded_files = 0
    size_max = _SIZE_MAX

    while q:
        if cancel is not None:
            dirs_popped += 1
            if (dirs_popped & 4095) == 0 and cancel():
                raise MftTreeError("cancelled")
        mft = q_popleft()
        p_sid = dir_sid[mft]
        dir_file_sz = 0
        dir_file_act = -1
        k = first[mft]
        while k >= 0:
            c = child_map[k]
            sid += 1
            parent_sid_arr[sid] = p_sid
            name_k_arr[sid] = k
            mt_v = mtime_arr[c]
            if mt_v:
                mtime_sid[sid] = mt_v
            if rtag_sid_arr is not None:
                rt = reparse_tag_arr[c]
                if rt:
                    rtag_sid_arr[sid] = rt
            if has_ltargets:
                lt = lt_get(c)
                if lt:
                    ltarget_sid_map[sid] = lt
            if is_dir_arr[c]:
                is_dir_sid[sid] = 1
                dir_sids_append(sid)
                if dir_sid[c] == 0:
                    dir_sid[c] = sid
                    q_append(c)
            else:
                fsz = data_size_arr[c]
                if fsz == 0:
                    fsz = real_arr[k]
                if fsz:
                    size_sid[sid] = fsz
                    dir_file_sz += fsz
                av = actual_size_arr[c]
                if av >= 0:
                    actual_sid[sid] = av
                    dir_file_act = av if dir_file_act < 0 else (dir_file_act + av)
                else:
                    unrecorded_files += 1
            k = nxt[k]
        if dir_file_sz:
            size_sid[p_sid] = dir_file_sz if dir_file_sz < size_max else size_max
        if dir_file_act >= 0:
            actual_sid[p_sid] = dir_file_act if dir_file_act < size_max else size_max

    next_id = sid + 1
    dir_count = len(dir_sids) + 1  # 根节点 id=1 + 全部子目录
    file_count = (next_id - 1) - dir_count
    # 立即释放全部按 MFT 号/边号索引的中间数组，压低解码与发批阶段的峰值内存
    del (
        dir_sid,
        q,
        first,
        nxt,
        child_map,
        real_arr,
        is_dir_arr,
        data_size_arr,
        mtime_arr,
        reparse_tag_arr,
        link_target_arr,
        actual_size_arr,
        lt_get,
    )

    if _span_end:
        _span_end("mft_tree_bfs")

    # 仅倒序上卷目录节点（直接文件已在 BFS 阶段汇总到直接父目录，跳过 80%+ 文件行）
    if _span_start:
        _span_start("mft_tree_agg")
    for idx_d in range(len(dir_sids) - 1, -1, -1):
        s = dir_sids[idx_d]
        ps = parent_sid_arr[s]
        sz = size_sid[s]
        if sz:
            tot = size_sid[ps] + sz
            size_sid[ps] = tot if tot < size_max else size_max
        av = actual_sid[s]
        if av >= 0:
            pav = actual_sid[ps]
            if pav < 0:
                actual_sid[ps] = av
            else:
                tot_a = pav + av
                actual_sid[ps] = tot_a if tot_a < size_max else size_max
    del dir_sids
    total_size = size_sid[1] if next_id > 1 else 0
    total_actual_size = actual_sid[1] if next_id > 1 and actual_sid[1] >= 0 else 0
    if _span_end:
        _span_end("mft_tree_agg")

    if _span_start:
        _span_start("mft_tree_emit")

    # 逐片解码并边解边释放分片字节：避免全盘混入单个非 BMP 字符把 70MB 整块膨胀为 280MB UCS-4
    all_names: list[str] = []
    extend_names = all_names.extend
    for idx_b in range(len(blobs)):
        extend_names(blobs[idx_b].decode("utf-8", "replace").split("\x00"))
        blobs[idx_b] = b""
    blobs.clear()

    keep_all = on_batch is None
    rows: list = []
    batch_n = _ON_BATCH_SIZE

    root_rt = rtag_sid_arr[1] if rtag_sid_arr is not None else 0
    root_lt = ltarget_sid_map.get(1, "") if ltarget_sid_map else ""
    root_act = actual_sid[1] if actual_sid[1] >= 0 else None
    if root_rt and on_link is not None:
        on_link("", int(root_rt), root_lt)
    use_raw = raw_tuples and not keep_all
    root_row = (
        (1, None, "", size_sid[1], 1, mtime_sid[1], root_rt, root_lt, root_act)
        if use_raw
        else EntryRow(1, None, "", size_sid[1], 1, mtime_sid[1], root_rt, root_lt, root_act)
    )
    if keep_all:
        rows.append(root_row)

    has_lt_sid = bool(ltarget_sid_map)
    need_link_cb = on_link is not None and rtag_sid_arr is not None

    if use_raw and not need_link_cb:
        # 全 C 级 zip + map 批量构元组，消灭百万次 Python 字节码逐行循环
        zeros = itertools.repeat(0)
        empties = itertools.repeat("")
        get_nm = all_names.__getitem__
        first_hi = batch_n + 1  # 含 root_row 后第一批恰好满 batch_n 条，命中 writer 零拷贝直通
        lt_buckets: dict[int, dict[int, str]] = {}
        if has_lt_sid:
            for s_key, lt_val in ltarget_sid_map.items():
                if s_key >= 2:
                    b_idx = 0 if s_key < first_hi else (1 + (s_key - first_hi) // batch_n)
                    bucket = lt_buckets.get(b_idx)
                    if bucket is None:
                        lt_buckets[b_idx] = {s_key: lt_val}
                    else:
                        bucket[s_key] = lt_val
        pending_root: list | None = [root_row]
        cur_s = 2
        b_idx = 0
        while cur_s < next_id:
            if cancel is not None and cancel():
                raise MftTreeError("cancelled")
            hi = first_hi if b_idx == 0 else (cur_s + batch_n)
            if hi > next_id:
                hi = next_id
            act_slice = actual_sid[cur_s:hi]
            act_it = (
                act_slice
                if act_slice.count(-1) == 0
                else [None if av < 0 else av for av in act_slice]
            )
            rt_it = zeros if rtag_sid_arr is None else rtag_sid_arr[cur_s:hi]
            lt_b = lt_buckets.get(b_idx)
            lt_it = (
                empties
                if lt_b is None
                else [lt_b.get(s, "") for s in range(cur_s, hi)]
            )
            zipped = zip(
                range(cur_s, hi),
                parent_sid_arr[cur_s:hi],
                map(get_nm, name_k_arr[cur_s:hi]),
                size_sid[cur_s:hi],
                is_dir_sid[cur_s:hi],
                mtime_sid[cur_s:hi],
                rt_it,
                lt_it,
                act_it,
            )
            if pending_root is not None:
                batch = pending_root
                batch.extend(zipped)
                pending_root = None
            else:
                batch = list(zipped)
            on_batch(batch)
            cur_s = hi
            b_idx += 1
        if pending_root is not None:
            on_batch(pending_root)
    else:
        lt_sid_get = ltarget_sid_map.get
        if need_link_cb:
            def _name_of_sid(s_idx: int) -> str:
                nk = name_k_arr[s_idx]
                return all_names[nk] if nk >= 0 else ""

        batch = [root_row] if not keep_all else []
        cur_s = 2
        while cur_s < next_id:
            if cancel is not None and cancel():
                raise MftTreeError("cancelled")
            hi = cur_s + batch_n
            if hi > next_id:
                hi = next_id
            target_list = rows if keep_all else batch
            target_append = target_list.append
            for s in range(cur_s, hi):
                rt = rtag_sid_arr[s] if rtag_sid_arr is not None else 0
                lt = lt_sid_get(s, "") if (rt and has_lt_sid) else ""
                if rt and need_link_cb:
                    on_link(_rel_path_of(s, parent_sid_arr, _name_of_sid), int(rt), lt)
                av = actual_sid[s]
                nm = all_names[name_k_arr[s]]
                if use_raw:
                    target_append(
                        (
                            s,
                            parent_sid_arr[s],
                            nm,
                            size_sid[s],
                            is_dir_sid[s],
                            mtime_sid[s],
                            rt,
                            lt,
                            None if av < 0 else av,
                        )
                    )
                else:
                    target_append(
                        EntryRow(
                            s,
                            parent_sid_arr[s],
                            nm,
                            size_sid[s],
                            is_dir_sid[s],
                            mtime_sid[s],
                            rt,
                            lt,
                            None if av < 0 else av,
                        )
                    )
            if not keep_all and len(batch) >= batch_n:
                on_batch(batch)
                batch = []
            cur_s = hi
        if not keep_all and batch:
            on_batch(batch)

    if progress is not None:
        progress(file_count, "")

    if _span_end:
        _span_end("mft_tree_emit")

    return (
        rows,
        file_count,
        dir_count,
        total_size,
        total_actual_size,
        unrecorded_files,
    )


def build_entry_rows_from_compact(
    table: CompactMftTable,
    *,
    follow_reparse: bool = False,
    progress: Progress | None = None,
    cancel: Cancel | None = None,
    on_batch: OnBatch | None = None,
    timer: object | None = None,
    on_link: OnLink | None = None,
    consume_table: bool = False,
    raw_tuples: bool = False,
    links_only: bool = False,
) -> tuple[list[EntryRow], int, int, int, int, int]:
    """从紧凑表建树（热路径：无 ParsedRecord）。

    merge 优化：
    - 优先直通消费进程内多线程预填充的 ``table.columns`` 与 ``table.fold_chunks``，
      彻底跳过 30B meta 解包与中间数组复制；
    - 兼容旧的 ``meta`` + ``fold`` / ``names`` 格式，供测试与单进程整表路径使用。
    """
    global _size_warned
    _span_start = getattr(timer, "span_start", None)
    _span_end = getattr(timer, "span_end", None)

    n = table.n_records
    cols = table.columns
    if n <= 0:
        raise MftTreeError("empty compact MFT table")
    if cols is None and len(table.meta) < n * META_SIZE:
        raise MftTreeError("empty compact MFT table")

    if _span_start:
        _span_start("mft_tree_merge")

    if cols is not None:
        live = cols.live
        is_dir_arr = cols.is_dir
        data_size_arr = cols.data_size
        mtime_arr = cols.mtime
        actual_size_arr = cols.actual_size
        actual_src_arr = cols.actual_src
        base_of = cols.base_of
        ext_attrs = cols.ext_attrs
        if cols.size_overflow and not _size_warned:
            _size_warned = True
            applog.warn(
                "MFT：记录报出的文件大小超过卷容量上限，已按未采集处理"
            )
        if consume_table:
            table.columns = None
    else:
        meta = table.meta
        live = bytearray(n)
        is_dir_arr = bytearray(n)
        data_size_arr = array("q", [0]) * n
        mtime_arr = array("I", [0]) * n
        actual_size_arr = array("q", [-1]) * n
        actual_src_arr = bytearray(n)
        base_of = {}
        ext_attrs = []
        unpack_from = META.unpack_from
        size_limit = _SIZE_LIMIT

        for i in range(n):
            off = i * META_SIZE
            flags = meta[off]
            if flags & F_NONE:
                continue
            if not (flags & F_IN_USE):
                continue
            _f, src, base, mt, dsz, act = unpack_from(meta, off)
            if base != 0 and base != i:
                base_of[i] = base
                ext_attrs.append((i, flags, mt, dsz, act, src))
                continue
            live[i] = 1
            if flags & F_IS_DIR:
                is_dir_arr[i] = 1
            if dsz > 0:
                if dsz <= size_limit:
                    data_size_arr[i] = dsz
                else:
                    data_size_arr[i] = _clamp_size(dsz)
            if mt:
                mtime_arr[i] = mt if mt <= 0xFFFFFFFF else 0xFFFFFFFF
            if act >= 0:
                actual_size_arr[i] = act
                actual_src_arr[i] = src

        del meta
        if consume_table:
            table.meta = b""

    reparse_tag_arr = array("I", [0]) * n
    link_target_arr: dict[int, str] = {}

    for ext_num, flags, mt, dsz, act, src in ext_attrs:
        base_num = base_of[ext_num]
        if base_num < 0 or base_num >= n or not live[base_num]:
            continue
        if flags & F_IS_DIR:
            is_dir_arr[base_num] = 1
        if dsz > data_size_arr[base_num]:
            data_size_arr[base_num] = _clamp_size(dsz)
        if act >= 0:
            cur = actual_size_arr[base_num]
            cur_src = actual_src_arr[base_num]
            if cur < 0:
                actual_size_arr[base_num] = _clamp_size(act)
                actual_src_arr[base_num] = src
            elif src == ACTUAL_SRC_SPARSE and cur_src == ACTUAL_SRC_SPARSE:
                total = cur + _clamp_size(act)
                actual_size_arr[base_num] = total if total < _SIZE_MAX else _SIZE_MAX
            elif _src_rank(src) > _src_rank(cur_src):
                actual_size_arr[base_num] = _clamp_size(act)
                actual_src_arr[base_num] = src
        if mt and not mtime_arr[base_num]:
            mt_v = int(mt)
            mtime_arr[base_num] = (
                mt_v if 0 <= mt_v <= 0xFFFFFFFF else (0 if mt_v < 0 else 0xFFFFFFFF)
            )

    ext_attrs.clear()
    del actual_src_arr

    has_any_rtag = bool(table.reparse_tags)
    tag_from = array("i", [-1]) * n if has_any_rtag else None
    if tag_from is not None:
        base_get = base_of.get
        for own_pass in (True, False):
            for rel, tag in table.reparse_tags:
                if not 0 <= rel < n:
                    continue
                mapped = base_get(rel, rel) if base_of else rel
                if (mapped == rel) != own_pass or not 0 <= mapped < n:
                    continue
                if own_pass:
                    tag_from[mapped] = rel
                    reparse_tag_arr[mapped] = int(tag)
                else:
                    prev = tag_from[mapped]
                    if prev < 0 or (prev != mapped and rel < prev):
                        tag_from[mapped] = rel
                        reparse_tag_arr[mapped] = int(tag)
    del tag_from
    if consume_table:
        table.reparse_tags.clear()

    if MFT_ROOT >= n or not live[MFT_ROOT]:
        raise MftTreeError("MFT root record #5 missing")

    if table.link_targets:
        link_from: dict[int, int] = {}
        base_get = base_of.get
        for own_pass in (True, False):
            for rel, target in table.link_targets:
                if not 0 <= rel < n:
                    continue
                mapped = base_get(rel, rel) if base_of else rel
                if (mapped == rel) != own_pass or not 0 <= mapped < n:
                    continue
                if own_pass:
                    link_from[mapped] = rel
                    link_target_arr[mapped] = target
                else:
                    prev = link_from.get(mapped, -1)
                    if prev < 0 or (prev != mapped and rel < prev):
                        link_from[mapped] = rel
                        link_target_arr[mapped] = target
        link_from.clear()
    if consume_table:
        table.link_targets.clear()

    # 新分块直通路径：已折叠名字分片直接串链表，走零闭包 BFS 快路径
    fold_chunks = table.fold_chunks
    if fold_chunks is not None:
        m = sum(len(ch) for ch in fold_chunks)
        first = array("i", [-1]) * (n + 1)
        nxt = array("i", [-1]) * m
        child_map = array("i", [-1]) * m
        real_arr = array("q")
        blobs: list[bytes] = []

        k_base = 0
        ext_targets: set[int] = (
            {
                b
                for b in base_of.values()
                if 0 <= b < n and live[b] and b != MFT_ROOT
            }
            if base_of
            else set()
        )
        has_base_map = bool(base_of)
        base_get = base_of.get
        ext_groups: dict[int, list[tuple[int, int, int, int, int]]] = {}
        for ch in fold_chunks:
            clen = len(ch)
            if clen == 0:
                continue
            blob_idx = len(blobs)
            blobs.append(ch.utf8_blob)
            real_arr.extend(ch.real)
            ch_child = ch.child
            ch_parent = ch.parent
            ch_ns = ch.ns
            if has_base_map:
                for j in range(clen):
                    c = ch_child[j]
                    if 0 <= c < n:
                        if live[c]:
                            target = c
                        else:
                            target = base_get(c, -1)
                            if target < 0 or target >= n or not live[target]:
                                continue
                        if target == MFT_ROOT:
                            continue
                        p = ch_parent[j]
                        if 0 <= p <= n:
                            kk = k_base + j
                            if target in ext_targets:
                                ns_v = ch_ns[j] if ch_ns is not None and j < len(ch_ns) else 1
                                grp = ext_groups.get(target)
                                if grp is None:
                                    ext_groups[target] = [(kk, p, ns_v, blob_idx, j)]
                                else:
                                    grp.append((kk, p, ns_v, blob_idx, j))
                            else:
                                child_map[kk] = target
                                nxt[kk] = first[p]
                                first[p] = kk
            else:
                for j in range(clen):
                    c = ch_child[j]
                    if 0 <= c < n and live[c] and c != MFT_ROOT:
                        p = ch_parent[j]
                        if 0 <= p <= n:
                            kk = k_base + j
                            child_map[kk] = c
                            nxt[kk] = first[p]
                            first[p] = kk
            k_base += clen

        # 对存在扩展记录的文件补做跨主记录与扩展记录的短名过滤及 (父目录, 名字) 去重，
        # 避免短名留在主记录、长名落在扩展记录时被双算。
        if ext_groups:
            split_cache: dict[int, list[bytes]] = {}
            for target, items in ext_groups.items():
                has_win = False
                for _kk, _p, ns_v, _bi, _j in items:
                    if ns_v == 0 or ns_v == 1 or ns_v == 3:
                        has_win = True
                        break
                seen_ext: set[tuple[int, bytes]] = set()
                for kk, p, ns_v, bi, j in items:
                    if has_win and ns_v == 2:
                        continue
                    parts = split_cache.get(bi)
                    if parts is None:
                        parts = blobs[bi].split(b"\x00")
                        split_cache[bi] = parts
                    raw_nm = parts[j] if j < len(parts) else b""
                    key = (p, raw_nm)
                    if key in seen_ext:
                        continue
                    seen_ext.add(key)
                    child_map[kk] = target
                    nxt[kk] = first[p]
                    first[p] = kk
            split_cache.clear()
            ext_groups.clear()
        ext_targets.clear()

        if consume_table:
            table.fold_chunks = None
        del fold_chunks

        if _span_end:
            _span_end("mft_tree_merge")

        if links_only:
            return _build_links_only_from_linked(
                n=n,
                first=first,
                nxt=nxt,
                child_map=child_map,
                real_arr=real_arr,
                is_dir_arr=is_dir_arr,
                data_size_arr=data_size_arr,
                reparse_tag_arr=reparse_tag_arr,
                link_target_arr=link_target_arr,
                actual_size_arr=actual_size_arr,
                has_any_rtag=has_any_rtag,
                blobs=blobs,
                cancel=cancel,
                on_link=on_link,
                timer=timer,
            )

        root_mt = mtime_arr[MFT_ROOT]
        work = {
            "first": first,
            "nxt": nxt,
            "child_map": child_map,
            "real_arr": real_arr,
            "is_dir_arr": is_dir_arr,
            "data_size_arr": data_size_arr,
            "mtime_arr": mtime_arr,
            "reparse_tag_arr": reparse_tag_arr,
            "link_target_arr": link_target_arr,
            "actual_size_arr": actual_size_arr,
        }
        del (
            first,
            nxt,
            child_map,
            real_arr,
            live,
            is_dir_arr,
            data_size_arr,
            mtime_arr,
            reparse_tag_arr,
            link_target_arr,
            actual_size_arr,
            cols,
            base_of,
        )
        return _build_fast_from_linked(
            n=n,
            m=m,
            root_mtime=root_mt,
            work=work,
            has_any_rtag=has_any_rtag,
            blobs=blobs,
            progress=progress,
            cancel=cancel,
            on_batch=on_batch,
            timer=timer,
            on_link=on_link,
            raw_tuples=raw_tuples,
        )

    # 兼容旧路径：FoldNames 或 CompactNames（供单进程小表及旧测试使用）
    child_of: Callable[[int], list[tuple[int, int | str, int]]] | None = None
    children: dict[int, list[tuple[int, str, int]]] | None = None
    fold = table.fold
    if fold is not None:
        m = len(fold)
        first = array("i", [-1]) * (n + 1)
        nxt = array("i", [-1]) * m
        child_map = array("i", [-1]) * m
        for k in range(m):
            c = fold.child[k]
            if c < 0 or c >= n:
                continue
            target = base_of.get(c, c)
            if target == MFT_ROOT or target < 0 or target >= n or not live[target]:
                continue
            p = fold.parent[k]
            if p < 0 or p > n:
                continue
            child_map[k] = target
            nxt[k] = first[p]
            first[p] = k

        def child_of(p: int) -> list[tuple[int, int, int]]:
            out: list[tuple[int, int, int]] = []
            k = first[p] if 0 <= p <= n else -1
            while k >= 0:
                out.append((child_map[k], k, fold.real[k]))
                k = nxt[k]
            out.reverse()
            return out

    else:
        children = defaultdict(list)
        names = table.names
        nn = len(names)
        i = 0
        while i < nn:
            idx0 = names.idx[i]
            j = i + 1
            while j < nn and names.idx[j] == idx0:
                j += 1
            if 0 <= idx0 < n:
                target = base_of.get(idx0, idx0)
                if target != MFT_ROOT and 0 <= target < n and live[target]:
                    has_win = False
                    for k in range(i, j):
                        if names.ns[k] in (0, 1, 3):
                            has_win = True
                            break
                    seen: set[tuple[int, str]] = set()
                    for k in range(i, j):
                        ns = names.ns[k]
                        if has_win and ns == 2:
                            continue
                        parent = names.parent[k]
                        name = names.name_at(k)
                        key = (parent, name)
                        if key in seen:
                            continue
                        seen.add(key)
                        children[parent].append((target, name, names.real[k]))
            i = j

    if _span_end:
        _span_end("mft_tree_merge")

    return _build_from_base(
        root_mtime=mtime_arr[MFT_ROOT],
        is_dir=is_dir_arr,
        data_size=data_size_arr,
        mtime=mtime_arr,
        children=children,
        reparse_tag=reparse_tag_arr,
        link_target=link_target_arr,
        actual_size=actual_size_arr,
        follow_reparse=follow_reparse,
        progress=progress,
        cancel=cancel,
        on_batch=on_batch,
        timer=timer,
        live=live,
        on_link=on_link,
        child_of=child_of,
        fold=fold,
    )


def build_entry_rows(
    parsed: list[ParsedRecord | None],
    *,
    follow_reparse: bool = False,
    progress: Progress | None = None,
    cancel: Cancel | None = None,
    on_batch: OnBatch | None = None,
    timer: object | None = None,
) -> tuple[list[EntryRow], int, int, int, int, int]:
    """从 ParsedRecord 列表建树（兼容 / 测试路径）。"""
    _span_start = getattr(timer, "span_start", None)
    _span_end = getattr(timer, "span_end", None)

    if _span_start:
        _span_start("mft_tree_merge")
    by_num = _merge_extensions(parsed)
    if MFT_ROOT not in by_num:
        raise MftTreeError("MFT root record #5 missing")
    edges = _name_edges(by_num)
    if _span_end:
        _span_end("mft_tree_merge")

    is_dir = {num: rec.is_directory for num, rec in by_num.items()}
    data_size = {num: rec.data_size for num, rec in by_num.items()}
    mtime = {num: rec.mtime for num, rec in by_num.items()}
    reparse_tag = {num: rec.reparse_tag for num, rec in by_num.items()}
    link_target = {num: rec.link_target for num, rec in by_num.items()}
    actual_size = {num: rec.actual_size for num, rec in by_num.items()}
    children: dict[int, list[tuple[int, str, int]]] = defaultdict(list)
    for parent, lst in edges.items():
        for child_mft, fn in lst:
            children[parent].append((child_mft, fn.name, int(fn.real_size or 0)))

    return _build_from_base(
        root_mtime=by_num[MFT_ROOT].mtime,
        is_dir=is_dir,
        data_size=data_size,
        mtime=mtime,
        children=children,
        reparse_tag=reparse_tag,
        link_target=link_target,
        actual_size=actual_size,
        follow_reparse=follow_reparse,
        progress=progress,
        cancel=cancel,
        on_batch=on_batch,
        timer=timer,
    )


def build_entries(
    parsed: list[ParsedRecord | None],
    *,
    follow_reparse: bool = False,
    progress: Progress | None = None,
    cancel: Cancel | None = None,
) -> tuple[list[Entry], int, int, int]:
    """兼容旧接口：返回 :class:`Entry` 列表（内部走 :func:`build_entry_rows`）。"""
    rows, file_count, dir_count, total_size, _total_actual, _unrec = (
        build_entry_rows(
            parsed,
            follow_reparse=follow_reparse,
            progress=progress,
            cancel=cancel,
        )
    )
    entries = [
        Entry(
            id=r.id,
            parent_id=r.parent_id,
            name=r.name,
            size=r.size,
            is_dir=bool(r.is_dir),
            mtime=r.mtime,
            reparse_tag=r.reparse_tag,
            link_target=r.link_target,
            actual_size=r.actual_size,
        )
        for r in rows
    ]
    return entries, file_count, dir_count, total_size
