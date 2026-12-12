"""快照列举、归纳文件夹、选择对话框、删除与备注（JS-API Mixin）。"""

from __future__ import annotations

import os
import subprocess

from core import applog, i18n, store, fs_browse, fs_delete
from core.compress import CompressError
from core.snapshot import SnapshotError

from app import dialogs
from app.bootstrap import _delete_error_message, _snapshot_dir_error_message


class SnapshotsMixin:
    """快照文件与归纳文件夹相关方法。"""

    def list_snapshots(self) -> list[dict] | dict:
        """返回默认目录（含一层归纳文件夹）下所有快照的摘要（新→旧）。

        快照目录当前不可用时返回 ``{"error": 可读文案}``，不把空列表当成
        正常结果，也不让内部异常穿过桥接层。
        """
        try:
            return [i.to_dict() for i in store.list_snapshots()]
        except store.SnapshotDirUnavailable as exc:
            return {"error": _snapshot_dir_error_message(exc.reason)}
        except OSError:
            return {"error": _snapshot_dir_error_message()}

    def list_snapshot_folders(self) -> list[str] | dict:
        """返回快照根下一层归纳文件夹名（按名称排序）。"""
        try:
            return store.list_snapshot_folders()
        except store.SnapshotDirUnavailable as exc:
            return {"error": _snapshot_dir_error_message(exc.reason)}
        except OSError:
            return {"error": _snapshot_dir_error_message()}

    def create_snapshot_folder(self, name: str) -> dict:
        """在快照根下新建一层归纳文件夹。"""
        try:
            folder = store.create_snapshot_folder(str(name or ""))
        except store.SnapshotDirUnavailable as exc:
            return {"error": _snapshot_dir_error_message(exc.reason)}
        except ValueError as exc:
            return {"error": i18n.t(
                f"文件夹名称无效：{exc}",
                f"Invalid folder name: {exc}")}
        except OSError as exc:
            return {"error": i18n.t(
                f"创建文件夹失败：{exc}",
                f"Failed to create folder: {exc}")}
        return {"ok": True, "folder": folder}

    def move_snapshot_to_folder(self, path: str, folder: str = "") -> dict:
        """把快照移入归纳文件夹；``folder`` 空串表示移回快照根。"""
        self._close_diff_if_matches(path)
        raw_path = str(path or "").strip()
        old_path = os.path.abspath(raw_path) if raw_path else ""
        try:
            new_path = store.move_snapshot_to_folder(
                str(path or ""), folder if folder is not None else ""
            )
        except store.SnapshotDirUnavailable as exc:
            return {"error": _snapshot_dir_error_message(exc.reason)}
        except ValueError as exc:
            return {"error": str(exc)}
        except store.StoreError as exc:
            return {"error": str(exc)}
        except SnapshotError as exc:
            return {"error": str(exc)}
        except OSError as exc:
            return {"error": i18n.t(
                f"移动失败：{exc}",
                f"Move failed: {exc}")}
        if old_path:
            store.remap_snapshot_path_refs(old_path=old_path, new_path=new_path)
        info = store.snapshot_info(new_path)
        return {
            "ok": True,
            "path": new_path,
            "folder": info.folder or "",
        }

    def rename_snapshot_folder(self, old_name: str, new_name: str) -> dict:
        """重命名快照根下的一层归纳文件夹。"""
        self._close_diff_locked()
        try:
            old_clean = store.sanitize_folder_name(str(old_name or ""))
            base = store.get_snapshot_dir()
            name = store.rename_snapshot_folder(
                str(old_name or ""), str(new_name or "")
            )
        except store.SnapshotDirUnavailable as exc:
            return {"error": _snapshot_dir_error_message(exc.reason)}
        except ValueError as exc:
            return {"error": i18n.t(
                f"文件夹名称无效：{exc}",
                f"Invalid folder name: {exc}")}
        except SnapshotError as exc:
            return {"error": str(exc)}
        except OSError as exc:
            return {"error": i18n.t(
                f"重命名失败：{exc}",
                f"Rename failed: {exc}")}
        if old_clean and name and old_clean != name:
            store.remap_snapshot_path_refs(
                old_dir=os.path.join(base, old_clean),
                new_dir=os.path.join(base, name),
            )
        return {"ok": True, "folder": name}

    def delete_snapshot_folder(
        self,
        name: str,
        force: bool = False,
        permanent: bool = False,
        move_out: bool = False,
    ) -> dict:
        """删除归纳文件夹；默认仅空夹，``force`` 时连同内含快照删除。

        ``permanent`` 仅作用于夹内快照文件：默认进回收站。
        ``move_out`` 时把夹内快照移回快照根（未归类），不删除文件。
        """
        # 若对比会话持有夹内文件，先关
        with self._diff_lock:
            self._close_diff()
        try:
            folder_clean = store.sanitize_folder_name(str(name or ""))
            base = store.get_snapshot_dir()
            result = store.delete_snapshot_folder(
                str(name or ""),
                force=bool(force),
                permanent=bool(permanent),
                move_out=bool(move_out),
            )
        except store.SnapshotDirUnavailable as exc:
            return {"error": _snapshot_dir_error_message(exc.reason)}
        except ValueError as exc:
            return {"error": str(exc)}
        except SnapshotError as exc:
            return {"error": str(exc)}
        except fs_delete.DeleteError as exc:
            code = str(exc.message or exc)
            return {
                "error": _delete_error_message(code),
                "code": code,
            }
        except OSError as exc:
            return {"error": i18n.t(
                f"删除文件夹失败：{exc}",
                f"Failed to delete folder: {exc}")}
        store.sync_deleted_folder_refs(
            base,
            folder_clean,
            move_out=bool(move_out),
            force=bool(force),
            result=result,
        )
        return {
            "ok": True,
            "permanent": bool(permanent),
            "count": int(result.get("processed", 0)),
            "renamed": list(result.get("renamed", [])),
        }

    def read_snapshot_infos(self, paths: list | None = None) -> dict:
        """读取任意路径上的快照摘要（用于「从其它位置导入」）。

        Returns:
            ``{"items": [SnapshotInfo dict...], "errors": [{"path", "error"}]}``
        """
        items: list[dict] = []
        errors: list[dict] = []
        for raw in paths or []:
            if not isinstance(raw, str) or not raw.strip():
                continue
            path = os.path.abspath(raw.strip())
            try:
                items.append(store.snapshot_info(path).to_dict())
            except SnapshotError as exc:
                errors.append({"path": path, "error": str(exc)})
            except OSError as exc:
                errors.append({"path": path, "error": str(exc)})
        return {"items": items, "errors": errors}

    def fs_quick_places(self) -> dict:
        """返回应用内路径选择器左侧快捷目录、本机盘符及已有快照路径汇总。"""
        return {
            "ok": True,
            "places": fs_browse.list_quick_places(),
            "snapshot_roots": fs_browse.list_snapshot_roots(),
        }

    def fs_list_dir(
        self,
        path: str = "",
        base_dir: str = "",
        mode: str = "folder",
        extensions: list | tuple | str | None = None,
        show_hidden: bool = False,
        limit: int = 500,
    ) -> dict:
        """只读枚举指定目录的子文件夹与匹配文件。"""
        return fs_browse.list_directory(
            path,
            base_dir=base_dir,
            mode=mode,
            extensions=extensions,
            show_hidden=bool(show_hidden),
            limit=limit,
        )

    def choose_folder(self) -> dict:
        """弹出原生文件夹选择对话框，返回 ``{"path": ...}`` 或空。

        对话框统一经 :mod:`app.dialogs` 打开，异常转成可读错误对象。
        """
        if self._window is None:
            return {"path": ""}
        try:
            paths = dialogs.create_file_dialog(self._window, "folder")
        except dialogs.DialogError:
            return {"error": i18n.t(
                "无法打开文件夹选择窗口，请稍后重试。",
                "Cannot open the folder selection window. Try again later.",
            )}
        if not paths:
            return {"path": ""}
        return {"path": paths[0]}

    def choose_snapshot_files(self) -> dict:
        """弹出原生「打开文件」对话框，多选 ``.db`` / ``.dbz``。

        Returns:
            ``{"paths": [...]}``；取消则为空列表，失败为错误对象。
        """
        if self._window is None:
            return {"paths": []}
        file_types = (
            "Snapshot files (*.db;*.dbz)",
            "All files (*.*)",
        )
        try:
            paths = dialogs.create_file_dialog(
                self._window,
                "open",
                allow_multiple=True,
                file_types=file_types,
            )
        except dialogs.DialogError:
            return {"error": i18n.t(
                "无法打开文件选择窗口，请稍后重试。",
                "Cannot open the file selection window. Try again later.",
            )}
        if not paths:
            return {"paths": []}
        return {"paths": list(paths)}

    def delete_snapshot(self, path: str, permanent: bool = False) -> dict:
        """删除一个快照文件。

        顺序很关键：**先**释放对比会话（它持有该文件的 sqlite 只读连接，
        Windows 上打开的句柄会让删除报 WinError 32），**再**删文件。
        默认进回收站；``permanent=True`` 彻底删除。
        备注写在快照文件内，随文件一起删除。
        """
        self._close_diff_if_matches(path)
        try:
            store.delete_snapshot(path, permanent=bool(permanent))
        except fs_delete.DeleteError as exc:
            code = str(exc.message or exc)
            return {
                "error": _delete_error_message(code),
                "code": code,
            }
        except OSError as exc:
            return {"error": i18n.t(
                f"删除失败，文件可能正被其它程序占用：{exc}",
                f"Delete failed; the file may be in use by another program: {exc}",
            )}
        if str(path or "").strip():
            store.remap_snapshot_path_refs(remove_path=os.path.abspath(str(path).strip()))
        return {
            "ok": True,
            "permanent": bool(permanent),
            "recycled": not bool(permanent),
        }

    def set_snapshot_note(self, path: str, note: str) -> dict:
        """把备注写入快照文件本身（``.db`` meta / ``.dbz`` meta.json）。"""
        self._close_diff_if_matches(path)
        try:
            text = store.set_note(str(path or ""), note if note is not None else "")
        except ValueError as exc:
            return {"error": str(exc)}
        except (OSError, SnapshotError, CompressError) as exc:
            return {"error": i18n.t(
                f"保存备注失败：{exc}", f"Failed to save note: {exc}")}
        return {"ok": True, "note": text, "path": os.path.abspath(str(path or ""))}

    def set_pinned_snapshots(self, paths: list | None = None) -> dict:
        """整体写回置顶快照列表，返回落盘后的权威值。

        置顶只影响左侧列表在同一文件夹内的排序，不动快照文件本身。
        """
        return {
            "ok": True,
            "pinned_snapshots": store.set_pinned_snapshots(paths or []),
        }

    def set_snapshot_order(
        self, paths: list | None = None, sort_mode: str | None = None
    ) -> dict:
        """整体写回手动排序快照列表（可选同步更新排序模式），返回落盘后的权威值。"""
        order, effective_sort = store.set_snapshot_order_and_sort(
            paths or [], sort_mode
        )
        return {
            "ok": True,
            "snapshot_order": order,
            "snapshot_sort": effective_sort,
        }

    def set_snapshot_sort(self, mode: str = "time-desc") -> dict:
        """设置左侧快照列表排序模式并落盘。"""
        return {
            "ok": True,
            "snapshot_sort": store.set_snapshot_sort(mode),
        }

    # ---- 应用日志（内存；默认不落盘） ------------------------------------

    def reveal_path(self, root: str, rel_path: str) -> dict:
        """在资源管理器中定位一个对比节点对应的真实路径。

        目录：直接打开该文件夹（比 /select 更稳，尤其含空格路径）。
        文件：explorer ``/select,`` + 路径分两个参数传入（list 形式，
        空格/单引号由 CreateProcess 原样传递，勿拼成单个带引号字符串）。
        目标已不存在时退而求其次打开父目录。
        """
        full = os.path.join(root, rel_path) if rel_path else root
        full = os.path.normpath(full)
        try:
            if os.path.isdir(full):
                # 对比树多为目录；startfile 走 Shell 关联，空格路径可靠
                os.startfile(full)  # noqa: S606
                return {"ok": True}
            if os.path.isfile(full) or os.path.exists(full):
                # /select, 与路径必须是两个 argv；合成 "/select,path" 或
                # '/select,"path"' 在含空格时会落到「文档」/此电脑。
                # 见 https://stackoverflow.com/questions/281888
                windir = os.environ.get("WINDIR") or r"C:\Windows"
                explorer = os.path.join(windir, "explorer.exe")
                subprocess.Popen(  # noqa: S603
                    [explorer, "/select,", full]
                )
                return {"ok": True}
        except OSError as exc:
            return {
                "error": i18n.t(
                    f"无法打开：{full}\n{exc}",
                    f"Cannot open: {full}\n{exc}",
                )
            }
        parent = os.path.dirname(full)
        if parent and os.path.isdir(parent):
            try:
                os.startfile(parent)  # noqa: S606
            except OSError as exc:
                return {
                    "error": i18n.t(
                        f"无法打开：{parent}\n{exc}",
                        f"Cannot open: {parent}\n{exc}",
                    )
                }
            return {"ok": True, "message": i18n.t(
                "该项已不存在，已打开其所在目录",
                "This item no longer exists; opened its parent folder instead")}
        return {"message": i18n.t(
            f"路径已不存在：{full}", f"Path no longer exists: {full}")}
