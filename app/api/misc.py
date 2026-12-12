"""应用日志、更新检查、卸载与收尾（JS-API Mixin）。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time

from app import bootstrap, dialogs
from core import applog, i18n, store
from core.compress import clear_session_cache
from core.differ import Diff
from version import (
    GITHUB_LATEST_API,
    GITHUB_RELEASES_URL,
    __version__ as APP_VERSION,
    compare_versions,
    normalize_version,
)

from app.bootstrap import _window_title

# 拉起新进程后等这么久再确认它还活着。只认「进程没有立刻退出」，不认
# 「窗口已经出现」：单文件打包要先把运行环境展开，那段时间进程活着但
# 界面还没出来，若等窗口出现要好几秒，用户会以为按钮点了没反应。
_RESTART_GRACE_SECONDS = 1.2


def _wait_process_alive(proc: subprocess.Popen, seconds: float) -> bool:
    """在给定时间内反复确认子进程没有提前退出。"""
    deadline = time.time() + seconds
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        time.sleep(0.1)
    return True



class MiscMixin:
    """不属于单一功能域的杂项方法。"""

    # 本进程是被「立即重启」结束的：退出清理要跳过浏览器缓存，
    # 那时新进程可能已经在用同一个目录。
    _restarting = False
    _uninstalled = False

    def mark_uninstalled(self) -> dict:
        """标记已完成卸载清理：随后关闭窗口时直接彻底退出前后端。"""
        self._uninstalled = True
        return {"ok": True}

    def list_perf_drives(self) -> dict:
        """列出本机固定磁盘，供性能参数按盘设置使用。

        每项带该盘当前保存的三项参数，0 表示跟随默认。
        名字不能叫 list_fixed_drives：反查那边已有同名方法，同名会被它遮蔽。
        """
        from core.perf_probe import list_perf_drives as _list_perf_drives

        return _list_perf_drives()

    def get_app_log(self, limit: int = 400) -> dict:
        """返回进程内内存日志（旧→新）。不落盘；导出另走 export。"""
        try:
            n = int(limit)
        except (TypeError, ValueError):
            n = 400
        cap = int(applog.get_entries_cap())
        n = max(1, min(n, cap))
        return {
            "ok": True,
            "entries": applog.get_entries(n),
            "count": applog.count(),
            "persisted": False,
            "entries_cap": cap,
            "env": applog.get_env_summary(),
            "min_level": applog.get_min_level(),
            "sanitize": applog.get_sanitize_enabled(),
        }

    def clear_app_log(self) -> dict:
        """清空内存日志。"""
        n = applog.clear()
        applog.info("Log cleared by user")
        return {"ok": True, "cleared": n, "count": applog.count()}

    def uninstall_app_data(self, delete_data: bool = True) -> dict:
        """设置页「卸载」：清理应用数据目录（不含用户自定义快照路径）。

        ``delete_data`` 默认 True：删除 ``%LOCALAPPDATA%\\WhoShitsOnMyC`` 下
        全部内容。False 时仅删 settings.yaml。
        **不**删除用户自选的外部快照目录，也**不**删除程序本身。
        """
        self._close_diff_locked()
        task_removed = False
        task_warning = ""
        try:
            from core import win_task

            st = win_task.query_task_status()
            if st.get("installed"):
                unreg = win_task.unregister_background_task()
                task_removed = bool(unreg.get("removed") or unreg.get("ok"))
                if not task_removed:
                    task_warning = i18n.t(
                        "未能移除开机自启计划任务（可能需要管理员权限），请手动以管理员身份移除。",
                        "Could not remove the startup scheduled task (administrator rights may be required).",
                    )
        except Exception as exc:  # noqa: BLE001
            applog.warn(f"uninstall task cleanup failed: {exc}")
        try:
            result = store.wipe_app_data(delete_data=bool(delete_data))
        except Exception as exc:  # noqa: BLE001
            applog.exception("uninstall_app_data failed", exc)
            return {"error": i18n.t(
                f"卸载清理失败：{exc}", f"Uninstall cleanup failed: {exc}")}
        if not result.get("ok") and "unsafe_root" in (result.get("errors") or []):
            return {
                "error": i18n.t(
                    "数据目录指向磁盘根目录或网络共享的最外层目录，清理已取消。请重新选择数据文件夹后再试。",
                    "The data folder points at a drive root or the top level of a network share, so cleanup was cancelled. Choose the data folder again and retry.",
                ),
                **result,
            }
        if result.get("ok"):
            applog.info(
                f"Uninstall cleanup ok delete_data={bool(delete_data)} "
                f"removed={len(result.get('removed') or [])}"
            )
        else:
            applog.warn(
                f"Uninstall cleanup partial errors={len(result.get('errors') or [])}"
            )
        out = {
            "ok": bool(result.get("ok")),
            "task_removed": task_removed,
            "task_warning": task_warning,
            **result,
        }
        return out

    def quit_app(self, stop_backend: bool = True, force: bool = False) -> dict:
        """关闭窗口并退出进程；卸载或拒绝风险确认时可强制关闭外部常驻后端。"""
        applog.info(f"quit_app requested stop_backend={bool(stop_backend)} force={bool(force)}")
        if stop_backend and not getattr(self, "_owns_backend", True):
            res = self.request_backend_shutdown(force=bool(force))
            if not force and res.get("code") == "BUSY":
                return res
        self._allow_close = True
        win = self._window
        if win is not None:
            try:
                win.destroy()
            except Exception as exc:  # noqa: BLE001
                applog.exception("quit_app window.destroy failed", exc)
                return {"error": str(exc)}
        return {"ok": True}

    def confirm_close_action(self, action: str = "tray", remember: bool = False) -> dict:
        """响应关闭主窗口弹窗的选择：tray 只关或休眠 GUI 窗口，exit 同时停止后台服务。"""
        act = str(action or "tray").strip().lower()
        if act == "exit":
            res = self.request_backend_shutdown()
            if res.get("code") == "BUSY":
                return res
        win = self._window
        if (
            act == "tray"
            and win is not None
            and hasattr(win, "suspend_to_tray")
            and callable(getattr(self, "get_backend_tray_keep_alive", None))
            and self.get_backend_tray_keep_alive()
        ):
            try:
                win.suspend_to_tray()
                return {"ok": True, "action": act, "remember": bool(remember), "suspended": True}
            except Exception as exc:  # noqa: BLE001
                applog.exception("confirm_close_action window.suspend_to_tray failed", exc)
        self._allow_close = True
        if win is not None:
            try:
                win.destroy()
            except Exception as exc:  # noqa: BLE001
                applog.exception("confirm_close_action window.destroy failed", exc)
                return {"error": str(exc)}
        return {"ok": True, "action": act, "remember": bool(remember)}

    def restart_app(self) -> dict:
        """重新启动程序：放掉单实例锁、拉起一个新进程、关闭当前窗口。

        打包运行时新进程会重新展开运行环境，所以「解包环境缺失」的提示里
        用它作为恢复手段。必须先放锁再拉起：单实例检测会在新进程启动时
        执行，锁还握着的话新进程会判定重复启动直接退出。拉起之后还要确认
        新进程真的活着再关窗，否则它自己起不来时两个进程会一起消失。
        """
        from backend.daemon import _base_launch_cmd, clean_pyinstaller_env

        base_cmd = _base_launch_cmd()
        if not base_cmd or not base_cmd[0]:
            return {"error": i18n.t(
                "无法确定程序所在位置，请手动重新打开。",
                "Cannot locate the program; please reopen it manually.",
            )}
        win_ref = getattr(self, "_window", None)
        set_skip_cleanup = getattr(win_ref, "set_skip_storage_cleanup", None)
        if not getattr(self, "_owns_backend", True):
            # 双进程模式下重启前先置 _restarting 防止 SSE backend-shutdown 或原生退出清掉新进程 WebView2 缓存，
            # 再优雅停掉旧后端并等待旧端口完全关闭。
            self._restarting = True
            self._allow_close = True
            if callable(set_skip_cleanup):
                set_skip_cleanup(True)
            sd_res = self.request_backend_shutdown(
                timeout=2.0, reason="restart", close_gui=False
            )
            if sd_res.get("code") == "BUSY":
                self._restarting = False
                self._allow_close = False
                if callable(set_skip_cleanup):
                    set_skip_cleanup(False)
                return sd_res
            old_port = int(getattr(self, "_backend_port", 0) or 0)
            if old_port > 0:
                from backend.runtime_state import probe_backend_health

                deadline = time.monotonic() + 2.5
                while time.monotonic() < deadline:
                    if probe_backend_health(old_port, timeout=0.25) is None:
                        break
                    time.sleep(0.05)
        bootstrap._release_single_instance()
        # 过滤掉内部双进程子标志，让重启后的新进程按完整入口启动
        clean_args: list[str] = []
        skip_next = False
        for arg in list(sys.argv[1:]):
            if skip_next:
                skip_next = False
                continue
            if arg == "--backend-port":
                skip_next = True
                continue
            if arg in ("--gui", "--backend", "--no-tray"):
                continue
            clean_args.append(arg)
        if callable(set_skip_cleanup):
            set_skip_cleanup(True)
        try:
            proc = subprocess.Popen(
                base_cmd + clean_args, close_fds=True, env=clean_pyinstaller_env()
            )
        except OSError as exc:
            # 拉不起来就把锁重新握回来，当前实例仍是唯一实例
            self._restarting = False
            self._allow_close = False
            if callable(set_skip_cleanup):
                set_skip_cleanup(False)
            bootstrap._acquire_single_instance()
            applog.exception("restart failed", exc)
            return {"error": exc.strerror or str(exc)}
        if not _wait_process_alive(proc, _RESTART_GRACE_SECONDS):
            # 新进程自己起不来（正是这个按钮要救的解包环境损坏场景）：
            # 锁已经放掉、窗口还没关，必须把锁握回来并留在当前窗口，
            # 否则两个进程一起消失，用户看到程序凭空不见。
            self._restarting = False
            self._allow_close = False
            if callable(set_skip_cleanup):
                set_skip_cleanup(False)
            bootstrap._acquire_single_instance()
            applog.warn(f"restart target exited early | code={proc.poll()}")
            return {
                "error": i18n.t(
                    "新的程序进程没有成功启动，当前窗口保持打开，请排除问题后重试。",
                    "The new process did not start. This window stays open; "
                    "resolve the underlying problem and try again.",
                )
            }
        applog.info("restart requested")
        self._restarting = True
        # 给新进程一点时间先拿到单实例锁，再关闭本进程的窗口。
        timer = threading.Timer(0.4, self._restart_close_window)
        timer.daemon = True
        timer.start()
        return {"ok": True}

    def _restart_close_window(self) -> None:
        """重启时的收尾：关闭窗口让主循环自然结束。"""
        self._allow_close = True
        win = self._window
        if win is None:
            return
        try:
            win.destroy()
        except Exception as exc:  # noqa: BLE001
            applog.exception("restart window.destroy failed", exc)

    def export_app_log(self) -> dict:
        """弹出「另存为」导出日志文本；取消则 cancelled。默认不自动写文件。"""
        if self._window is None:
            return {"error": i18n.t("窗口未就绪", "Window is not ready")}
        stamp = time.strftime("%Y%m%d-%H%M%S")
        default_name = f"WhoShitsOnMyC-log-{stamp}.txt"
        file_types = ("Text files (*.txt)", "All files (*.*)")
        try:
            paths = dialogs.create_file_dialog(
                self._window,
                "save",
                save_filename=default_name,
                file_types=file_types,
            )
        except dialogs.DialogError:
            return {"error": i18n.t(
                "无法打开保存窗口，请稍后重试。",
                "Cannot open the save window. Try again later.",
            )}
        if not paths:
            return {"cancelled": True}
        path = paths[0]
        if not path:
            return {"cancelled": True}
        if not path.lower().endswith(".txt"):
            path = path + ".txt"
        text = ""
        if not getattr(self, "_owns_backend", True) and getattr(self, "_backend_port", 0) > 0:
            st, body = self._post_backend_json("/api/cmd/log.format_export", {}, timeout=3.0)
            if st == 200 and body.get("ok"):
                text = str((body.get("data") or {}).get("text") or "")
        if not text:
            text = applog.format_export()
        try:
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
        except OSError as exc:
            applog.exception("export_app_log write failed", exc)
            return {"error": i18n.t(
                f"写入日志失败：{exc}", f"Failed to write log: {exc}")}
        applog.info("Log exported")
        return {"ok": True, "path": path, "bytes": len(text.encode("utf-8"))}

    # ---- 设置 -----------------------------------------------------------

    def check_for_updates(self) -> dict:
        """查询 GitHub 最新 Release，与本机版本比较。

        使用 stdlib，不依赖 httpx（精简版也可用）。
        返回：current / latest / update_available / release_url / html_url 等。
        """
        import urllib.error
        import urllib.request

        current = normalize_version(APP_VERSION) or APP_VERSION
        result: dict = {
            "ok": True,
            "current": current,
            "latest": "",
            "update_available": False,
            "release_url": GITHUB_RELEASES_URL,
            "html_url": GITHUB_RELEASES_URL,
            "name": "",
            "published_at": "",
        }
        req = urllib.request.Request(
            GITHUB_LATEST_API,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"WhoShitsOnMyC/{current}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:  # noqa: S310
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            # 404：仓库尚无 release
            if exc.code == 404:
                applog.info("check_for_updates: no releases on GitHub (404)")
                result["error"] = i18n.t(
                    "暂未找到已发布的版本",
                    "No published release found",
                )
                return result
            applog.exception("check_for_updates HTTP error", exc)
            result["ok"] = False
            result["error"] = i18n.t(
                f"检查更新失败（HTTP {exc.code}）",
                f"Update check failed (HTTP {exc.code})",
            )
            return result
        except urllib.error.URLError as exc:
            applog.exception("check_for_updates network error", exc)
            result["ok"] = False
            result["error"] = i18n.t(
                "网络不可用，无法检查更新",
                "Network unavailable; cannot check for updates",
            )
            return result
        except TimeoutError as exc:
            applog.exception("check_for_updates timeout", exc)
            result["ok"] = False
            result["error"] = i18n.t(
                "检查更新超时，请稍后重试",
                "Update check timed out; try again later",
            )
            return result
        except OSError as exc:
            applog.exception("check_for_updates failed", exc)
            result["ok"] = False
            result["error"] = i18n.t(
                f"检查更新失败：{exc}",
                f"Update check failed: {exc}",
            )
            return result

        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeError, ValueError) as exc:
            applog.exception("check_for_updates bad JSON", exc)
            result["ok"] = False
            result["error"] = i18n.t(
                "更新信息解析失败",
                "Failed to parse update info",
            )
            return result

        if not isinstance(data, dict):
            result["ok"] = False
            result["error"] = i18n.t(
                "更新信息格式异常",
                "Unexpected update info format",
            )
            return result

        tag = data.get("tag_name") or data.get("name") or ""
        latest = normalize_version(str(tag))
        html_url = data.get("html_url") or GITHUB_RELEASES_URL
        if not isinstance(html_url, str) or not html_url.startswith("http"):
            html_url = GITHUB_RELEASES_URL

        result["latest"] = latest or str(tag).strip()
        result["name"] = str(data.get("name") or "")
        result["published_at"] = str(data.get("published_at") or "")
        result["html_url"] = html_url
        # status: update=有新版 / latest=与发布相同 / ahead=本机高于发布
        cmp = compare_versions(latest, current)
        if cmp > 0:
            status = "update"
        elif cmp < 0:
            status = "ahead"
        else:
            status = "latest"
        result["status"] = status
        result["update_available"] = status == "update"
        applog.info(
            f"check_for_updates | current={current} latest={result['latest']} "
            f"status={status}"
        )
        return result

    def start_auto_update_check(self) -> None:
        """开启「自动检查更新」时，启动后台查询一次最新版本。

        有新版本则置全局标记并在窗口标题栏追加提示；网络失败静默。
        只在本函数启动的线程里执行，不阻塞界面。
        """
        if not store.get_auto_check_updates():
            return

        def _run() -> None:
            try:
                res = self.check_for_updates()
            except Exception as exc:  # noqa: BLE001 - 后台检查失败不影响使用
                applog.exception("auto update check failed", exc)
                return
            if res.get("update_available"):
                applog.info(
                    f"auto update check | update available: {res.get('latest')}"
                )
                bootstrap._update_available = True
                self._refresh_window_title()
                # 同时告知界面，让侧栏底部的 GitHub 按钮亮起红点；
                # 标题栏提示只在窗口激活时看得到，侧栏红点更不容易错过。
                self._emit("update-available", {
                    "latest": res.get("latest") or "",
                    "html_url": res.get("html_url") or GITHUB_RELEASES_URL,
                })

        threading.Thread(
            target=_run, name="auto-update-check", daemon=True
        ).start()

    def _apply_icon(self, ico_path: str) -> None:
        """把窗口标题栏/任务栏图标设成指定的 .ico（仅 Windows）。"""
        if os.name != "nt" or not os.path.exists(ico_path):
            return
        hwnd = self._titlebar.hwnd()
        if not hwnd:
            return
        try:
            import ctypes
            from ctypes import wintypes

            IMAGE_ICON = 1
            LR_LOADFROMFILE = 0x0010
            LR_DEFAULTSIZE = 0x0040
            WM_SETICON = 0x0080
            ICON_SMALL, ICON_BIG = 0, 1
            SM_CXICON, SM_CYICON = 11, 12
            SM_CXSMICON, SM_CYSMICON = 49, 50
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.LoadImageW.argtypes = [
                wintypes.HINSTANCE,
                wintypes.LPCWSTR,
                wintypes.UINT,
                ctypes.c_int,
                ctypes.c_int,
                wintypes.UINT,
            ]
            user32.LoadImageW.restype = wintypes.HANDLE
            user32.SendMessageW.argtypes = [
                wintypes.HWND,
                wintypes.UINT,
                wintypes.WPARAM,
                wintypes.LPARAM,
            ]
            user32.SendMessageW.restype = ctypes.c_ssize_t

            from core.win_env import get_dpi, get_metric_for_dpi

            dpi = get_dpi(hwnd=hwnd, user32=user32)
            sm_w = get_metric_for_dpi(SM_CXSMICON, dpi, fallback=16, user32=user32)
            sm_h = get_metric_for_dpi(SM_CYSMICON, dpi, fallback=16, user32=user32)
            bg_w = get_metric_for_dpi(SM_CXICON, dpi, fallback=32, user32=user32)
            bg_h = get_metric_for_dpi(SM_CYICON, dpi, fallback=32, user32=user32)
            hicon_sm = user32.LoadImageW(
                None, ico_path, IMAGE_ICON, sm_w, sm_h, LR_LOADFROMFILE
            )
            hicon_big = user32.LoadImageW(
                None, ico_path, IMAGE_ICON, bg_w, bg_h, LR_LOADFROMFILE
            )
            if not hicon_big:
                hicon_big = user32.LoadImageW(
                    None, ico_path, IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE
                )
            if hicon_sm or hicon_big:
                user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, hicon_sm or hicon_big)
                user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, hicon_big or hicon_sm)
                user32.DestroyIcon.argtypes = [wintypes.HICON]
                user32.DestroyIcon.restype = wintypes.BOOL
                prev_icons = getattr(self, "_win_hicons", ())
                for old_h in prev_icons:
                    if old_h and old_h not in (hicon_sm, hicon_big):
                        try:
                            user32.DestroyIcon(old_h)
                        except Exception:  # noqa: BLE001
                            pass
                self._win_hicons = tuple(h for h in (hicon_sm, hicon_big) if h)
        except Exception:  # noqa: BLE001 - 图标是锦上添花，失败不影响使用
            pass

    def _refresh_window_title(self) -> None:
        """按当前语言与是否管理员刷新窗口标题栏文案。"""
        title = _window_title()
        if self._window is None:
            return
        try:
            self._window.set_title(title)
        except Exception:  # noqa: BLE001
            try:
                self._window.title = title
            except Exception:  # noqa: BLE001
                pass
        try:
            self._emit("window-title", {"title": title})
        except Exception:  # noqa: BLE001
            pass

    def _sync_custom_titlebar_mode(self, enabled: bool) -> None:
        """切换主窗口的自绘/原生标题栏状态，并在从自绘切回原生时恢复系统标题栏深浅色。"""
        win = getattr(self, "_window", None)
        if win is None:
            return
        target = bool(enabled)
        prev = bool(getattr(win, "_custom_titlebar", False))
        if prev == target:
            return
        fn = getattr(win, "set_custom_titlebar", None)
        if callable(fn):
            try:
                fn(target)
            except Exception:  # noqa: BLE001
                pass
        if not target:
            tb = getattr(self, "_titlebar", None)
            if tb is not None and hasattr(tb, "apply"):
                try:
                    tb.apply(bool(getattr(tb, "dark", False)), force_nudge=True)
                except Exception:  # noqa: BLE001
                    pass

    def set_custom_titlebar(self, enabled: bool) -> dict:
        """前端预览/切换时动态切换自绘或原生标题栏。"""
        parsed = store._as_bool(enabled)
        target = bool(enabled) if parsed is None else parsed
        try:
            self._sync_custom_titlebar_mode(target)
        except Exception:  # noqa: BLE001
            pass
        return {"ok": True, "custom_titlebar": target}

    def set_window_bg_color(self, color: str) -> dict:
        """同步主窗口背景画刷颜色（严格校验合法 HEX）。"""
        raw = str(color or "").strip()
        if not raw.startswith("#") or len(raw) not in (4, 7):
            return {"ok": False, "error": "invalid color"}
        try:
            int(raw[1:], 16)
        except ValueError:
            return {"ok": False, "error": "invalid color"}
        win = getattr(self, "_window", None)
        fn = getattr(win, "set_background_color", None)
        if callable(fn):
            try:
                fn(raw)
            except Exception:  # noqa: BLE001
                pass
        return {"ok": True}

    def window_minimize(self) -> dict:
        """自绘标题栏：最小化窗口。"""
        win = getattr(self, "_window", None)
        fn = getattr(win, "minimize", None)
        if callable(fn):
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass
        return {"ok": True}

    def window_toggle_maximize(self) -> dict:
        """自绘标题栏：切换最大化与还原。"""
        win = getattr(self, "_window", None)
        fn = getattr(win, "toggle_maximize", None)
        if callable(fn):
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass
        return {"ok": True}

    def window_close(self) -> dict:
        """自绘标题栏：触发标准窗口关闭（完整保留关闭弹窗与托盘拦截）。"""
        win = getattr(self, "_window", None)
        fn = getattr(win, "request_close", None)
        if callable(fn):
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass
        return {"ok": True}

    def window_start_drag(self) -> dict:
        """自绘标题栏：启动原生窗口拖拽（支持 Aero Snap 贴边分屏）。"""
        win = getattr(self, "_window", None)
        fn = getattr(win, "start_drag", None)
        if callable(fn):
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass
        return {"ok": True}

    def window_is_maximized(self) -> dict:
        """查询窗口当前最大化状态与标题文案。"""
        win = getattr(self, "_window", None)
        fn = getattr(win, "is_maximized", None)
        maximized = False
        if callable(fn):
            try:
                maximized = bool(fn())
            except Exception:  # noqa: BLE001
                maximized = False
        return {
            "ok": True,
            "maximized": maximized,
            "title": _window_title(),
        }

    def _shutdown(self) -> None:
        """窗口关闭后、解释器退出前的收尾清理。

        顺序关键：先关对比会话释放 sqlite 对临时解压文件的只读句柄，
        再删临时文件；顺序反了会在 Windows 上触发 WinError 32，文件
        删除静默失败并遗留（这正是此前 temp 里 wsmc_*.db 不断堆积的
        根因，atexit 清理时 Diff 连接还开着）。由 :func:`main` 在
        ``webview.start()`` 返回后调用，先于 atexit 执行。
        设置页关闭「临时文件清理」时不删，文件留给下次启动或手动处理。
        """
        # 取消尚未触发的窗口尺寸防抖定时器，防止退出或卸载清理后回写 settings.yaml
        try:
            with self._window_size_lock:
                if self._window_size_timer is not None:
                    self._window_size_timer.cancel()
                    self._window_size_timer = None
                self._pending_window_size = None
        except Exception:  # noqa: BLE001
            pass
        cleanup = store.get_temp_cleanup()
        try:
            with self._diff_lock:
                self._close_diff(drop_decompress_cache=cleanup)
        except Exception as exc:  # noqa: BLE001 - 清理失败不阻断退出
            applog.exception("shutdown close diff failed", exc)
        if cleanup:
            try:
                clear_session_cache()
            except Exception as exc:  # noqa: BLE001
                applog.exception("shutdown clear session cache failed", exc)
