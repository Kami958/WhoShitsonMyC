"""目录层级对比：子节点合并、标记、大文件夹标记继承。"""

from __future__ import annotations

from .errors import DiffError
from ..models import DiffNode
from .classify import (
    _SideRow,
    _child_path,
    _classify,
    _conn_version,
    _propagate_ancestors,
    _read_side_link_ids,
    _size_of,
    _subtree_mark_id_sets,
)
from .children import _find_dir_id, _has_children, _merge_child_nodes, _norm_root
import os
from ..i18n import t


class DiffNodeMixin:

    def compare_children(
        self, parent: str, *, sort: bool = True
    ) -> list[DiffNode]:
        """对比某父目录下的直接子节点。

        Args:
            parent: 父目录相对路径；顶层用空字符串 ``""``。
            sort: 是否按 ``|delta|`` 从大到小排序（默认是）。

        Returns:
            该层每个子节点的 :class:`DiffNode` 列表。

        Raises:
            DiffError: ``parent`` 在两份快照中都不存在。
        """
        old_pid, new_pid = self._resolve_dir(parent)
        nodes = _merge_child_nodes(
            self._old,
            old_pid,
            self._new,
            new_pid,
            lambda name, o, n: self._node_from_sides(parent, name, o, n),
        )

        # 命中删除白名单的节点打标（UI 显示「白名单」徽标）。
        # 白名单读取或匹配失败一律兜底，不影响主流程。
        try:
            from core.fs_delete import path_matches_blacklist
            from core.store import get_delete_blacklist

            bl = get_delete_blacklist()
            if bl:
                root_abs = (self.new_meta.root or self.old_meta.root or "").rstrip("\\/")
                sep = "\\" if os.sep == "\\" else "/"
                for nd in nodes:
                    rel = (nd.path or "").replace("/", sep)
                    abs_path = root_abs + sep + rel if root_abs and rel else (rel or root_abs)
                    nd.whitelisted = path_matches_blacklist(abs_path, bl)
        except Exception:
            pass

        if sort:
            nodes.sort(key=lambda d: abs(d.delta), reverse=True)
        return nodes

    def ensure_marks(self) -> None:
        """启用「递归范围内含新增/已删除/变大/变小/链接」下钻标记，首次计算后复用。

        ``_subtree_added_ids`` / ``_subtree_removed_ids``：条目 id 集合，包含
        变更条目自身及其祖先。目录的大小是递归汇总的，深层文件的新增不会让
        目录 kind 变成 added；前端筛「新增/已删除」时据此保留目录作下钻入口，
        否则树会整层被滤空。

        ``_subtree_grew_ids`` / ``_subtree_shrank_ids``：同样的祖先传播，只是
        依据换成两侧同路径条目的字节数之差。需要一个目录整体变小、但内部
        仍有文件变大的情况：只看目录自身净变化量会把这类目录整条滤掉，用户
        看不到里面的变大项。

        ``_subtree_link_ids``：含链接的子树 id 集合（同样含祖先），供前端筛
        「链接」时保留下钻入口。v4+ 快照才可能有；v3 恒空。

        线性算法，不做递归 CTE：递归 CTE 在 SQLite 里每层迭代都重扫全表，
        大快照下慢一个量级；这里两侧各一次全表扫描，栈式拼出条目路径，
        按路径对齐后一次得出四组结果。
        """
        if self._marks_ready:
            return
        old_db, new_db = self._db_paths
        (
            self._subtree_added_ids,
            self._subtree_removed_ids,
            self._subtree_grew_ids,
            self._subtree_shrank_ids,
        ) = _subtree_mark_id_sets(old_db, new_db, self._size_source)
        self._marks_ready = True
        # 链接标记一并就绪（v3 侧无 reparse_tag 列，跳过）
        if self._link_ids_ready:
            return
        link_ids: set[int] = set()
        for conn, meta in ((self._old, self.old_meta), (self._new, self.new_meta)):
            if meta.format_version < 4:
                continue
            parents, ids = _read_side_link_ids(conn)
            link_ids |= _propagate_ancestors(ids, parents)
        self._subtree_link_ids = link_ids
        self._link_ids_ready = True

    def _node_from_sides(
        self,
        parent: str,
        name: str,
        o: _SideRow | None,
        n: _SideRow | None,
    ) -> DiffNode | None:
        """由两侧子行 ``(id, size, is_dir, mtime, reparse_tag, link_target,
        actual_size)`` 合成节点。大小按当前选的来源取数，来源那一格缺失时
        自动回落到逻辑占用。"""
        if o is None and n is None:
            return None
        path = _child_path(parent, name)
        is_dir = bool((o or n)[2])
        incomparable = path in self._skipped
        source = getattr(self, "_size_source", "actual")
        old_size, new_size, delta, kind = _classify(
            _size_of(o, source),
            _size_of(n, source),
            incomparable,
        )
        mtime = n[3] if n is not None else (o[3] if o is not None else 0)
        reparse_tag = int(n[4] if n is not None else (o[4] if o is not None else 0))
        link_target = n[5] if n is not None else (o[5] if o is not None else "")

        if is_dir:
            ids = (o[0] if o else None, n[0] if n else None)
            self._dir_ids[path] = ids
            has_children = _has_children(self._old, ids[0]) or _has_children(
                self._new, ids[1]
            )
            has_added = (
                self._marks_ready
                and ids[1] is not None
                and ids[1] in self._subtree_added_ids
            )
            has_removed = (
                self._marks_ready
                and ids[0] is not None
                and ids[0] in self._subtree_removed_ids
            )
            # 变大/变小按新侧 id 判：目录在新侧不存在时它已被归为删除，
            # 不该再以「内含变大项」的理由出现在变大筛选里。
            has_grew = (
                self._marks_ready
                and ids[1] is not None
                and ids[1] in self._subtree_grew_ids
            )
            has_shrank = (
                self._marks_ready
                and ids[1] is not None
                and ids[1] in self._subtree_shrank_ids
            )
            has_link = self._link_ids_ready and (
                (ids[0] is not None and ids[0] in self._subtree_link_ids)
                or (ids[1] is not None and ids[1] in self._subtree_link_ids)
            )
        else:
            has_children = False
            has_added = False
            has_removed = False
            has_grew = False
            has_shrank = False
            has_link = False

        return DiffNode(
            path=path,
            name=name,
            is_dir=is_dir,
            old_size=old_size,
            new_size=new_size,
            delta=delta,
            kind=kind,
            has_children=has_children,
            has_added=has_added,
            has_removed=has_removed,
            has_grew=has_grew,
            has_shrank=has_shrank,
            mtime=mtime,
            reparse_tag=reparse_tag,
            has_link=has_link,
            link_target=link_target,
        )

    def _resolve_dir(self, path: str) -> tuple[int | None, int | None]:
        """把目录相对路径解析成两侧的行 id（走缓存，缺则逐段解析补缓存）。

        Raises:
            DiffError: 路径在两份快照中都不存在。
        """
        cached = self._dir_ids.get(path)
        if cached is not None:
            return cached
        # 正常下钻总是命中缓存（父层对比时已写入）；逐段解析仅兜底
        # 「前端传来未见过的路径」这类异常情况。
        parts = path.split(os.sep)
        cur = ""
        for part in parts:
            parent_ids = self._dir_ids[cur]  # cur 必在缓存（自根起逐段建立）
            child = _child_path(cur, part)
            if child not in self._dir_ids:
                self._dir_ids[child] = (
                    _find_dir_id(self._old, parent_ids[0], part),
                    _find_dir_id(self._new, parent_ids[1], part),
                )
            cur = child
        ids = self._dir_ids[path]
        if ids == (None, None):
            raise DiffError(
                t(f"目录在两份快照中都不存在：{path}",
                  f"Folder does not exist in either snapshot: {path}")
            )
        return ids

    def _lookup_rel_size_in_conn(self, conn, rel_parts: list[str]) -> int | None:
        """在单侧快照连接中按路径段 O(depth) 查找文件或目录的已汇总大小。"""
        root_row = conn.execute(
            "SELECT id, size"
            + (", actual_size" if _conn_version(conn) >= 6 else "")
            + " FROM entries WHERE parent_id IS NULL"
        ).fetchone()
        if not root_row:
            return None
        has_actual = _conn_version(conn) >= 6
        if not rel_parts:
            sz = int(root_row[1] or 0)
            act = None if (not has_actual or root_row[2] is None) else int(root_row[2])
            return act if (self._size_source == "actual" and act is not None) else sz

        pid = int(root_row[0])
        last_idx = len(rel_parts) - 1
        cols = "id, size, actual_size" if has_actual else "id, size"
        for idx, seg in enumerate(rel_parts):
            is_last = idx == last_idx
            sql_exact = (
                f"SELECT {cols} FROM entries WHERE parent_id = ? AND name = ?"
                + ("" if is_last else " AND is_dir = 1")
            )
            row = conn.execute(sql_exact, (pid, seg)).fetchone()
            if row is None:
                # Windows 路径大小写不敏感回退
                sql_scan = (
                    f"SELECT name, {cols} FROM entries WHERE parent_id = ?"
                    + ("" if is_last else " AND is_dir = 1")
                )
                target_cf = seg.casefold()
                for cand in conn.execute(sql_scan, (pid,)):
                    if str(cand[0] or "").casefold() == target_cf:
                        row = cand[1:]
                        break
            if row is None:
                return None
            if is_last:
                sz = int(row[1] or 0)
                act = None if (not has_actual or row[2] is None) else int(row[2])
                return act if (self._size_source == "actual" and act is not None) else sz
            pid = int(row[0])
        return None

    def lookup_path_size(self, abs_or_rel_path: str) -> int | None:
        """按绝对路径或相对扫描根路径秒查当前活跃快照中的精确汇总大小。

        优先查最新侧快照（``self._new``），若缺失再回退旧侧快照；
        路径不在当前扫描根之内或快照中未收录时返回 ``None``。
        """
        raw = str(abs_or_rel_path or "").strip()
        if not raw:
            return None
        root = str(self.new_meta.root or self.old_meta.root or "").strip()
        rel = raw
        if os.path.isabs(raw):
            if not root:
                return None
            norm_root = _norm_root(root)
            norm_abs = os.path.normcase(os.path.normpath(raw))
            if norm_abs == norm_root:
                rel = ""
            else:
                prefix = norm_root if norm_root.endswith(os.sep) else norm_root + os.sep
                if not norm_abs.startswith(prefix):
                    return None
                rel = os.path.normpath(raw)[len(prefix):]
        rel_clean = rel.replace("/", "\\").strip("\\")
        parts = [p for p in rel_clean.split("\\") if p and p != "."]
        for conn in (self._new, self._old):
            try:
                hit = self._lookup_rel_size_in_conn(conn, parts)
            except Exception:
                hit = None
            if hit is not None:
                return hit
        return None
