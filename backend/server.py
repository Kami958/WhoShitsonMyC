"""零第三方依赖本地 HTTP + SSE 服务：动作式 RPC、全局事件流、CLI 流式扫描与静态页内存缓存托管。"""

from __future__ import annotations

import hmac
import json
import mimetypes
import os
import posixpath
import queue
import secrets
import select
import sys
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from core import applog
from version import __version__ as APP_VERSION

from .events import EventHub
from .protocol import (
    API_VERSION,
    ERR_BUSY,
    ERR_FORBIDDEN,
    ERR_INVALID_ARGS,
    ERR_NOT_FOUND,
    err_envelope,
    http_status_for_error,
    ok_envelope,
)
from .runtime_state import (
    clear_cli_launch_state,
    current_exe_path,
    current_launch_cmd,
    default_runtime_file_path,
    gui_token_file_for_runtime,
    install_file_for_runtime,
    remove_gui_token_state,
    remove_runtime_state,
    write_gui_token_state,
    write_install_state,
    write_runtime_state,
)
from .scheduler import BackendScheduler

# 仅限同一 Python 进程内存可见的端口 -> GUI 凭据映射（外部进程无法读取，供内嵌模式与单测使用）
_LOCAL_GUI_TOKENS_LOCK = threading.Lock()
_LOCAL_GUI_TOKENS_BY_PORT: dict[int, str] = {}


def get_local_gui_token(port: int) -> str:
    """查询同进程内监听指定本地端口的后端 GUI 会话凭据（非同进程返回空串）。"""
    with _LOCAL_GUI_TOKENS_LOCK:
        return str(_LOCAL_GUI_TOKENS_BY_PORT.get(int(port or 0), "") or "")

# 单次 JSON 请求体最大允许字节数（8 MiB，足够覆盖大批量路径删除列表）
_MAX_BODY_BYTES = 8 * 1024 * 1024
_TERMINAL_STREAM_EVENTS = frozenset(
    {
        "scan-done",
        "scan-cancelled",
        "scan-error",
        "delete-done",
        "migrate-dir-done",
        "migrate-dir-restore-done",
        "link-find-done",
        "mft-proc-test-done",
        "mft-proc-test-error",
        "mft-proc-test-cancelled",
        "settings-applied",
        "task-finished",
        "task-cancelled",
        "task-failed",
    }
)


def _guess_mime(rel_path: str) -> str:
    low = rel_path.lower()
    if low.endswith(".html") or low.endswith(".htm"):
        return "text/html; charset=utf-8"
    if low.endswith(".js"):
        return "application/javascript; charset=utf-8"
    if low.endswith(".css"):
        return "text/css; charset=utf-8"
    if low.endswith(".json"):
        return "application/json; charset=utf-8"
    if low.endswith(".svg"):
        return "image/svg+xml"
    if low.endswith(".ico"):
        return "image/x-icon"
    if low.endswith(".png"):
        return "image/png"
    ctype, _ = mimetypes.guess_type(rel_path)
    return ctype or "application/octet-stream"


def _load_static_cache(web_dir: str) -> dict[str, tuple[bytes, str]]:
    """一次性将前端静态资源读入内存，打包态即使临时解包目录被清也不白屏。"""
    cache: dict[str, tuple[bytes, str]] = {}
    root = os.path.abspath(web_dir)
    if not os.path.isdir(root):
        return cache
    for dirpath, _dirnames, filenames in os.walk(root):
        for fname in filenames:
            full = os.path.join(dirpath, fname)
            rel = os.path.relpath(full, root).replace("\\", "/")
            try:
                with open(full, "rb") as fh:
                    cache[rel] = (fh.read(), _guess_mime(rel))
            except OSError as exc:
                applog.warn(f"cache static asset failed: {rel} | {exc}")
    return cache


def _normalize_static_rel(url_path: str) -> str | None:
    """将请求路径安全规范化为 ``web/`` 下相对路径，阻拦任何路径穿越。"""
    raw = urllib.parse.unquote(url_path or "/")
    if "\\" in raw or "\x00" in raw:
        return None
    parts = [p for p in raw.split("/") if p]
    if any(p in (".", "..") for p in parts):
        return None
    rel = posixpath.join(*parts) if parts else "index.html"
    if rel.endswith("/") or not rel:
        rel = "index.html"
    return rel


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, RequestHandlerClass, owner: "BackendHttpServer"):
        self.owner = owner
        super().__init__(server_address, RequestHandlerClass)


class BackendHttpServer:
    """监听 ``127.0.0.1`` 的唯一后端本地 HTTP/SSE 服务。"""

    def __init__(
        self,
        scheduler: BackendScheduler,
        hub: EventHub,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        web_dir: str | None = None,
        cache_static: bool | None = None,
        runtime_file: str | None = None,
        app_version: str = APP_VERSION,
        is_admin: bool | None = None,
        on_open_gui: Any = None,
        on_shutdown: Any = None,
        pre_dispatch_guard: Any = None,
        gui_token: str | None = None,
    ) -> None:
        self.scheduler = scheduler
        self.hub = hub
        self.host = host
        self._requested_port = int(port or 0)
        self.web_dir = os.path.abspath(web_dir) if web_dir else ""
        self.web_v2_dir = (
            os.path.abspath(os.path.join(os.path.dirname(self.web_dir), "web_v2"))
            if self.web_dir
            else ""
        )
        self.web_shared_dir = (
            os.path.abspath(os.path.join(os.path.dirname(self.web_dir), "web_shared"))
            if self.web_dir
            else ""
        )
        self._cache_static = (
            bool(getattr(sys, "frozen", False)) if cache_static is None else bool(cache_static)
        )
        self._static_cache: dict[str, tuple[bytes, str]] | None = None
        self._has_v2_cache = False
        self._runtime_file_requested = runtime_file or default_runtime_file_path()
        self._custom_runtime_file = bool(
            runtime_file or os.environ.get("WSMC_RUNTIME_FILE", "").strip()
        )
        self.runtime_file_actual = ""
        self.install_file_actual = ""
        self.gui_token_file_actual = ""
        self.app_version = str(app_version or APP_VERSION)
        self.is_admin = self._detect_admin() if is_admin is None else bool(is_admin)
        self._on_open_gui = on_open_gui
        self._on_shutdown = on_shutdown
        self._pre_dispatch_guard = pre_dispatch_guard

        self.instance_id = uuid.uuid4().hex
        self.gui_token = (
            str(gui_token or "").strip()
            or os.environ.pop("WSMC_GUI_TOKEN", "").strip()
            or secrets.token_urlsafe(32)
        )
        self.started_at = time.time()
        self.port = 0
        self._httpd: _QuietThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._stopped = threading.Event()
        self._stop_lock = threading.Lock()

    @staticmethod
    def _detect_admin() -> bool:
        from core.win_env import is_admin

        return is_admin(default_non_win=False)

    def health_payload(self) -> dict[str, Any]:
        return {
            "instance_id": self.instance_id,
            "pid": os.getpid(),
            "port": self.port,
            "exe_path": current_exe_path(),
            "app_version": self.app_version,
            "api_version": API_VERSION,
            "admin": self.is_admin,
            "started_at": self.started_at,
            "busy": not self.scheduler.is_idle(),
        }

    def start(self) -> int:
        if self._httpd is not None:
            return self.port
        if self.web_dir and self._cache_static:
            cache = _load_static_cache(self.web_dir)
            if self.web_v2_dir and os.path.isfile(os.path.join(self.web_v2_dir, "index.html")):
                for rel_v2, payload in _load_static_cache(self.web_v2_dir).items():
                    cache[f"v2/{rel_v2}"] = payload
            if self.web_shared_dir and os.path.isdir(self.web_shared_dir):
                for rel_shared, payload in _load_static_cache(self.web_shared_dir).items():
                    cache[f"shared/{rel_shared}"] = payload
            self._static_cache = cache
            self._has_v2_cache = "v2/index.html" in cache

        handler_cls = _make_handler_class()
        self._httpd = _QuietThreadingHTTPServer(
            (self.host, self._requested_port), handler_cls, owner=self
        )
        self.port = int(self._httpd.server_address[1])
        with _LOCAL_GUI_TOKENS_LOCK:
            _LOCAL_GUI_TOKENS_BY_PORT[self.port] = self.gui_token
        self._stopped.clear()

        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.2},
            daemon=True,
            name="wsmc-backend-http",
        )
        self._thread.start()

        if self._runtime_file_requested:
            self.runtime_file_actual = write_runtime_state(
                self._runtime_file_requested,
                {
                    "port": self.port,
                    "pid": os.getpid(),
                    "instance_id": self.instance_id,
                    "exe_path": current_exe_path(),
                    "app_version": self.app_version,
                    "api_version": API_VERSION,
                    "admin": self.is_admin,
                    "started_at": self.started_at,
                },
            )
            clear_cli_launch_state(
                self.runtime_file_actual or self._runtime_file_requested,
                not_instance_id=self.instance_id,
            )
            token_target = gui_token_file_for_runtime(self.runtime_file_actual or self._runtime_file_requested)
            self.gui_token_file_actual = write_gui_token_state(
                token_target,
                {
                    "token": self.gui_token,
                    "port": self.port,
                    "pid": os.getpid(),
                    "instance_id": self.instance_id,
                },
            )
            install_target = install_file_for_runtime(self.runtime_file_actual or self._runtime_file_requested)
            self.install_file_actual = write_install_state(
                install_target,
                {
                    "exe_path": current_exe_path(),
                    "launch_cmd": current_launch_cmd(),
                    "frozen": bool(getattr(sys, "frozen", False)),
                    "app_version": self.app_version,
                    "updated_at": time.time(),
                },
            )
        applog.info(f"backend HTTP server started on http://{self.host}:{self.port}")
        return self.port

    def stop(self, *, close_gui: bool = True, reason: str = "backend_exit") -> None:
        with self._stop_lock:
            if self._stopped.is_set() and self._httpd is None:
                return
            self._stopped.set()
            httpd = self._httpd
            self._httpd = None
            thread = self._thread
            self._thread = None
            runtime_file = self.runtime_file_actual
            self.runtime_file_actual = ""
            token_file = self.gui_token_file_actual
            self.gui_token_file_actual = ""

        with _LOCAL_GUI_TOKENS_LOCK:
            _LOCAL_GUI_TOKENS_BY_PORT.pop(self.port, None)
        # 先下线运行状态、会话凭据与 CLI 拉起记录文件，再停止端口监听，避免正常退出被误判为终端强杀
        if runtime_file:
            remove_runtime_state(runtime_file, self.instance_id)
            clear_cli_launch_state(runtime_file, expected_instance_id=self.instance_id)
        if token_file:
            remove_gui_token_state(token_file, self.instance_id)
        shutdown_reason = str(reason or "backend_exit")
        try:
            self.hub.emit("backend-shutdown", {"reason": shutdown_reason})
            if self.hub.gui_subscriber_count() > 0:
                time.sleep(0.08)
        except Exception:  # noqa: BLE001
            pass
        # 若关联的桌面主窗口正处于托盘休眠态，前端 JS 暂停收不到 SSE；
        # 按当前后端端口发同步 Win32 关闭消息，令其立即销毁并释放单实例锁。
        # GUI 主动触发 restart_app（close_gui=False / reason=="restart"）时必须跳过，
        # 避免抢先销毁正在拉起新进程并承担失败兜底的当前窗口。
        if (
            close_gui
            and shutdown_reason != "restart"
            and self.port > 0
            and not os.environ.get("PYTEST_CURRENT_TEST")
        ):
            try:
                from core.win_env import close_existing_app_window

                close_existing_app_window(backend_port=self.port)
            except Exception:  # noqa: BLE001
                pass
        self.hub.close_all()
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:  # noqa: BLE001
                pass
            try:
                httpd.server_close()
            except Exception:  # noqa: BLE001
                pass
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=3.0)
        if callable(self._on_shutdown):
            try:
                self._on_shutdown()
            except Exception:  # noqa: BLE001
                pass

    def relocate_state_files(self, new_data_dir: str) -> None:
        """数据目录切换成功后，同步将运行时的 runtime.json 与 install.json 迁入新目录。"""
        if self._custom_runtime_file or not new_data_dir or self.port <= 0:
            return
        from .runtime_state import RUNTIME_FILENAME, remove_install_state

        new_runtime_req = os.path.join(os.path.abspath(new_data_dir), RUNTIME_FILENAME)
        old_runtime = self.runtime_file_actual or self._runtime_file_requested
        old_token = self.gui_token_file_actual
        old_install = self.install_file_actual
        if old_runtime and os.path.normcase(os.path.abspath(old_runtime)) == os.path.normcase(new_runtime_req):
            return

        new_runtime_actual = write_runtime_state(
            new_runtime_req,
            {
                "port": self.port,
                "pid": os.getpid(),
                "instance_id": self.instance_id,
                "exe_path": current_exe_path(),
                "app_version": self.app_version,
                "api_version": API_VERSION,
                "admin": self.is_admin,
                "started_at": self.started_at,
            },
        )
        new_token_target = gui_token_file_for_runtime(new_runtime_actual or new_runtime_req)
        new_token_actual = write_gui_token_state(
            new_token_target,
            {
                "token": self.gui_token,
                "port": self.port,
                "pid": os.getpid(),
                "instance_id": self.instance_id,
            },
        )
        new_install_target = install_file_for_runtime(new_runtime_actual or new_runtime_req)
        new_install_actual = write_install_state(
            new_install_target,
            {
                "exe_path": current_exe_path(),
                "launch_cmd": current_launch_cmd(),
                "frozen": bool(getattr(sys, "frozen", False)),
                "app_version": self.app_version,
                "updated_at": time.time(),
            },
        )
        if old_runtime:
            remove_runtime_state(old_runtime, self.instance_id)
        if old_token and os.path.normcase(os.path.abspath(old_token)) != os.path.normcase(
            os.path.abspath(new_token_actual or new_token_target)
        ):
            remove_gui_token_state(old_token, self.instance_id)
        if old_install and os.path.normcase(os.path.abspath(old_install)) != os.path.normcase(
            os.path.abspath(new_install_actual or new_install_target)
        ):
            remove_install_state(old_install)
        if old_runtime:
            old_dir = os.path.dirname(os.path.abspath(old_runtime))
            try:
                os.rmdir(old_dir)
            except OSError:
                pass
        self._runtime_file_requested = new_runtime_req
        self.runtime_file_actual = new_runtime_actual
        self.gui_token_file_actual = new_token_actual
        self.install_file_actual = new_install_actual

    def read_static_asset(self, url_path: str) -> tuple[bytes, str] | None:
        rel = _normalize_static_rel(url_path)
        if rel is None:
            return None
        if rel == "v2":
            rel = "v2/index.html"
        if self._static_cache is not None:
            hit = self._static_cache.get(rel)
            if hit is not None:
                return hit
            # 纯 web/ 裁剪包不含 web_v2/ 时，对 /v2/* 访问安全回落至 classic web/
            if rel.startswith("v2/") and not self._has_v2_cache:
                fallback_rel = rel[3:] or "index.html"
                return self._static_cache.get(fallback_rel)
            return None
        base_dir = self.web_dir
        fs_rel = rel
        if rel.startswith("shared/"):
            if not self.web_shared_dir or not os.path.isdir(self.web_shared_dir):
                return None
            fs_rel = rel[7:]
            if not fs_rel:
                return None
            base_dir = self.web_shared_dir
        elif rel.startswith("v2/"):
            has_v2_front = bool(
                self.web_v2_dir and os.path.isfile(os.path.join(self.web_v2_dir, "index.html"))
            )
            base_dir = self.web_v2_dir if has_v2_front else self.web_dir
            fs_rel = rel[3:] or "index.html"
        if not base_dir:
            return None
        full = os.path.abspath(os.path.join(base_dir, *fs_rel.split("/")))
        try:
            if os.path.commonpath([base_dir, full]) != base_dir:
                return None
        except ValueError:
            return None
        if not os.path.isfile(full):
            return None
        try:
            with open(full, "rb") as fh:
                return fh.read(), _guess_mime(fs_rel)
        except OSError:
            return None


def _socket_peer_closed(sock) -> bool:
    """非阻塞探测客户端 TCP 是否已关闭（用于 SSE 空闲期快速感知 CLI 断连）。"""
    if sock is None:
        return True
    try:
        r, _, _ = select.select([sock], [], [], 0.0)
        if not r:
            return False
        data = sock.recv(1, 2)  # MSG_PEEK = 2
        return len(data) == 0
    except OSError:
        return True
    except Exception:  # noqa: BLE001
        return False


def _make_handler_class():
    class _BackendRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def address_string(self) -> str:
            # 严禁标准库做反向 DNS 查询，避免本地回环请求无故卡顿 2 秒
            return str(self.client_address[0])

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # 静音标准库默认 stderr 访问日志，防打包态无控制台报错与刷屏
            return

        @property
        def owner(self) -> BackendHttpServer:
            return self.server.owner  # type: ignore[attr-defined]

        def _send_json(self, status: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> tuple[dict[str, Any] | None, str]:
            length_str = self.headers.get("Content-Length", "0")
            try:
                length = int(length_str)
            except ValueError:
                return None, "invalid Content-Length"
            if length < 0 or length > _MAX_BODY_BYTES:
                return None, "request body too large"
            if length == 0:
                return {}, ""
            raw = self.rfile.read(length)
            try:
                obj = json.loads(raw.decode("utf-8"))
            except ValueError as exc:
                return None, f"invalid json: {exc}"
            if not isinstance(obj, dict):
                return None, "json body must be an object"
            return obj, ""

        def _req_lang(self) -> str | None:
            val = (self.headers.get("X-Wsmc-Lang") or "").strip().lower()
            return val if val in ("zh", "en") else None

        def _has_valid_gui_token(
            self, query_params: dict[str, list[str]] | None = None
        ) -> bool:
            expected = str(getattr(self.owner, "gui_token", "") or "")
            if not expected:
                return False
            supplied = (self.headers.get("X-Wsmc-Token") or "").strip()
            if not supplied and query_params:
                supplied = str((query_params.get("token") or [""])[0] or "").strip()
            if not supplied:
                return False
            return hmac.compare_digest(supplied, expected)

        def _req_source(self) -> str:
            """判定请求信任域：仅持有有效桌面会话凭据的请求可归入 gui/schedule，其余一律归为外部受限 cli 域。"""
            val = (self.headers.get("X-Wsmc-Source") or "").strip().lower()
            if val == "cli":
                return "cli"
            if self._has_valid_gui_token():
                return "schedule" if val == "schedule" else "gui"
            return "cli"

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path

            if path == "/api/health":
                self._send_json(200, ok_envelope(self.owner.health_payload()))
                return
            if path == "/api/status":
                req_src = self._req_source()
                guard = self.owner._pre_dispatch_guard
                if req_src == "cli" and callable(guard):
                    blocked = guard("app.status", {}, lang=self._req_lang(), source=req_src)
                    if blocked is not None:
                        st = http_status_for_error(blocked["error"]["code"])
                        self._send_json(st, blocked)
                        return
                status = self.owner.scheduler.get_status()
                status["runtime"] = self.owner.health_payload()
                self._send_json(200, ok_envelope(status))
                return
            if path == "/api/events":
                qs = urllib.parse.parse_qs(parsed.query)
                client = (qs.get("client") or ["generic"])[0]
                if client == "gui" and not self._has_valid_gui_token(qs):
                    client = "generic"
                if client == "gui" and self.owner.runtime_file_actual:
                    # 桌面 GUI 已合法接入该后台：后续无论 GUI 侧如何操作/关闭，均不再归类为“CLI 命令一结束就被宿主静默强杀”
                    clear_cli_launch_state(
                        self.owner.runtime_file_actual,
                        expected_instance_id=self.owner.instance_id,
                    )
                self._handle_global_sse(client_kind=client)
                return

            # 静态资源托管
            asset = self.owner.read_static_asset(path)
            if asset is None:
                self._send_json(404, err_envelope(ERR_NOT_FOUND, "Not found"))
                return
            body, ctype = asset
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _check_csrf_and_content_type(self) -> tuple[int, str]:
            sec_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_site == "cross-site":
                return 403, "cross-site request rejected"
            origin = (self.headers.get("Origin") or "").strip().rstrip("/")
            if origin:
                allowed = (
                    f"http://127.0.0.1:{self.owner.port}",
                    f"http://localhost:{self.owner.port}",
                )
                if origin.lower() not in allowed:
                    return 403, "cross-origin request rejected"
            length_str = self.headers.get("Content-Length", "0")
            try:
                length = int(length_str)
            except ValueError:
                length = 0
            if length > 0:
                ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if ctype and ctype != "application/json":
                    return 415, "Content-Type must be application/json"
            return 0, ""

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            bad_status, bad_reason = self._check_csrf_and_content_type()
            if bad_status:
                self._send_json(bad_status, err_envelope("FORBIDDEN" if bad_status == 403 else ERR_INVALID_ARGS, bad_reason))
                return
            body, err_msg = self._read_json_body()
            if body is None:
                self._send_json(400, err_envelope(ERR_INVALID_ARGS, err_msg))
                return

            if path == "/api/control/cancel":
                req_src = self._req_source()
                guard = self.owner._pre_dispatch_guard
                if req_src == "cli" and callable(guard):
                    blocked = guard("app.cancel", body, lang=self._req_lang(), source=req_src)
                    if blocked is not None:
                        st = http_status_for_error(blocked["error"]["code"])
                        self._send_json(st, blocked)
                        return
                tid = body.get("task_id")
                res = self.owner.scheduler.cancel_task(
                    task_id=str(tid) if tid else None
                )
                self._send_json(200, res)
                return

            if path == "/api/control/ask-reply":
                req_src = self._req_source()
                req_lang = self._req_lang()
                try:
                    ask_id = int(body.get("ask_id") or body.get("askId") or 0)
                except (TypeError, ValueError):
                    ask_id = 0
                raw_action = body.get("action")
                if req_src == "cli":
                    if raw_action is None or str(raw_action).strip() == "":
                        msg = (
                            "Missing reply action (continue / force / cancel)"
                            if req_lang == "en"
                            else "缺少回复动作（continue / force / cancel）"
                        )
                        self._send_json(400, err_envelope(ERR_INVALID_ARGS, msg))
                        return
                    action = str(raw_action)
                    guard = self.owner._pre_dispatch_guard
                    if callable(guard):
                        blocked = guard(
                            "migrate.ask_reply",
                            {"ask_id": ask_id, "action": action},
                            lang=req_lang,
                            source=req_src,
                        )
                        if blocked is not None:
                            st = http_status_for_error(blocked["error"]["code"])
                            self._send_json(st, blocked)
                            return
                else:
                    action = str(raw_action or "continue")
                res = self.owner.scheduler.answer_ask(ask_id, action)
                st = 200 if res.get("ok") else http_status_for_error(res["error"]["code"])
                self._send_json(st, res)
                return

            if path == "/api/control/open-gui":
                cb = self.owner._on_open_gui
                opened = bool(cb()) if callable(cb) else False
                self._send_json(200, ok_envelope({"opened": opened}))
                return

            if path == "/api/control/shutdown":
                req_src = self._req_source()
                req_lang = self._req_lang()
                force = bool(body.get("force", False))
                if req_src != "gui":
                    if force:
                        msg = (
                            "External clients are not allowed to force-stop active background tasks."
                            if req_lang == "en"
                            else "安全限制：禁止外部进程强制中断正在执行的后台任务并关闭服务。"
                        )
                        self._send_json(403, err_envelope(ERR_FORBIDDEN, msg))
                        return
                    guard = self.owner._pre_dispatch_guard
                    if callable(guard):
                        blocked = guard("app.shutdown", body, lang=req_lang, source=req_src)
                        if blocked is not None:
                            st = http_status_for_error(blocked["error"]["code"])
                            self._send_json(st, blocked)
                            return
                if not self.owner.scheduler.is_idle():
                    if force:
                        try:
                            self.owner.scheduler.cancel_task()
                        except Exception:  # noqa: BLE001
                            pass
                    else:
                        st_info = self.owner.scheduler.get_status()
                        self._send_json(
                            409,
                            err_envelope(
                                ERR_BUSY,
                                "Backend has an active task and cannot shut down now.",
                                details={"active_task": st_info.get("active_task")},
                            ),
                        )
                        return
                had_gui = self.owner.hub.gui_subscriber_count() > 0
                shutdown_reason = str(body.get("reason") or "backend_exit")
                close_gui = bool(body.get("close_gui", True)) and shutdown_reason != "restart"
                self._send_json(200, ok_envelope({"shutting_down": True, "had_gui": had_gui}))
                threading.Thread(
                    target=self.owner.stop,
                    kwargs={"close_gui": close_gui, "reason": shutdown_reason},
                    daemon=True,
                    name="wsmc-backend-shutdown",
                ).start()
                return

            if path == "/api/stream/scan":
                self._handle_stream_action("scan.start", body, source="cli")
                return

            if path.startswith("/api/stream/cmd/"):
                action = path[len("/api/stream/cmd/") :].strip("/")
                self._handle_stream_action(action, body, source=self._req_source())
                return

            if path.startswith("/api/cmd/"):
                action = path[len("/api/cmd/") :].strip("/")
                req_lang = self._req_lang()
                req_src = self._req_source()
                help_probe = (self.headers.get("X-Wsmc-Help-Probe") or "").strip() == "1"
                guard = self.owner._pre_dispatch_guard
                if callable(guard):
                    guard_body = {**body, "_help_probe": True} if help_probe else body
                    blocked = guard(action, guard_body, lang=req_lang, source=req_src)
                    if blocked is not None:
                        st = http_status_for_error(blocked["error"]["code"])
                        self._send_json(st, blocked)
                        return
                res = self.owner.scheduler.dispatch(
                    action,
                    body,
                    lang=req_lang,
                    source=req_src,
                )
                st = 200 if res.get("ok") else http_status_for_error(res["error"]["code"])
                self._send_json(st, res)
                return

            self._send_json(404, err_envelope(ERR_NOT_FOUND, f"Unknown endpoint: {path}"))

        def _begin_sse_headers(self) -> None:
            # SSE 为长流式响应，结束后直接关闭连接，避免 HTTP/1.1 keep-alive 粘包
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()

        def _handle_global_sse(self, *, client_kind: str) -> None:
            snapshot = self.owner.scheduler.get_status()
            snapshot["runtime"] = self.owner.health_payload()
            sub = self.owner.hub.subscribe(
                client_kind=client_kind,
                initial_snapshot=snapshot,
            )
            try:
                self._begin_sse_headers()
                last_ping = time.monotonic()
                while not self.owner._stopped.is_set():
                    try:
                        msg = sub.get(timeout=0.5)
                    except queue.Empty:
                        if _socket_peer_closed(self.connection):
                            break
                        if time.monotonic() - last_ping >= 15.0:
                            last_ping = time.monotonic()
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                        continue
                    if msg is None:
                        break
                    self.wfile.write(msg.to_sse_bytes())
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                sub.close()

        def _handle_stream_action(self, action: str, body: dict[str, Any], *, source: str = "cli") -> None:
            req_lang = self._req_lang()
            guard = self.owner._pre_dispatch_guard
            if callable(guard):
                blocked = guard(action, body, lang=req_lang, source=source)
                if blocked is not None:
                    st = http_status_for_error(blocked["error"]["code"])
                    self._send_json(st, blocked)
                    return

            # 先预生成 task_id 并提前订阅，彻底消除快速失败任务在订阅前发出终态事件的竞态
            preset_tid = uuid.uuid4().hex
            sub = self.owner.hub.subscribe(client_kind="cli", task_filter=preset_tid)
            res = self.owner.scheduler.dispatch(
                action,
                body,
                lang=req_lang,
                source=source,
                task_id=preset_tid,
            )
            if not res.get("ok"):
                sub.close()
                st = http_status_for_error(res["error"]["code"])
                self._send_json(st, res)
                return

            task_id = str((res.get("data") or {}).get("task_id") or "")
            if not task_id:
                sub.close()
                self._send_json(200, res)
                return
            disconnected = False
            finished = False
            try:
                self._begin_sse_headers()
                last_ping = time.monotonic()
                while not self.owner._stopped.is_set():
                    if _socket_peer_closed(self.connection):
                        disconnected = True
                        break
                    try:
                        msg = sub.get(timeout=0.2)
                    except queue.Empty:
                        if time.monotonic() - last_ping >= 5.0:
                            last_ping = time.monotonic()
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                        continue
                    if msg is None:
                        break
                    self.wfile.write(msg.to_sse_bytes())
                    self.wfile.flush()
                    if msg.event in _TERMINAL_STREAM_EVENTS:
                        finished = True
                        break
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                disconnected = True
            finally:
                sub.close()
                if disconnected and not finished and task_id:
                    # 精确核对 task_id 取消，绝不误杀其他任务
                    self.owner.scheduler.cancel_task(task_id=task_id)

    return _BackendRequestHandler
