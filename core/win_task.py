"""Windows 任务计划程序封装：显式确认登记、事后回查验真、路径变动检测与卸载同步清理。

严格原则：
1. 仅在用户显式点击确认后才调用登记或更新，绝不静默写入系统任务计划。
2. 每次登记/更新/删除后必做事后回查（Query XML），防止安全软件静默拦截造成假成功。
3. 所有命令行调用隐藏控制台窗口（CREATE_NO_WINDOW），避免打包态闪烁黑框。
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import uuid
import xml.etree.ElementTree as ET
from typing import Any
from xml.sax.saxutils import escape as _xml_escape

from core import applog, i18n

DEFAULT_TASK_NAME = "WhoShitsOnMyC_AutoStart"
_TASK_NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
_CREATE_NO_WINDOW = 0x08000000


def _is_admin() -> bool:
    from core.win_env import is_admin

    return is_admin(default_non_win=False)


def _current_user_id() -> str:
    domain = (os.environ.get("USERDOMAIN") or "").strip()
    user = (os.environ.get("USERNAME") or "").strip()
    if domain and user:
        return f"{domain}\\{user}"
    return user


def default_launch_target() -> tuple[str, str]:
    """返回当前程序用于任务计划登记的可执行路径与启动参数。"""
    exe = os.path.abspath(sys.executable or "")
    if getattr(sys, "frozen", False):
        return exe, "--backend"
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    app_py = os.path.join(repo_root, "app.py")
    return exe, f'"{app_py}" --backend'


def _decode_console_bytes(raw: bytes | str | None) -> str:
    """稳健解码 schtasks 输出：兼容 UTF-16、UTF-8 与中文 Windows OEM/MBCS 编码。"""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    if not raw:
        return ""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    for enc in ("mbcs", "gbk", "cp936"):
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", errors="replace")


def _run_schtasks(cmd: list[str], *, timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "timeout": timeout,
    }
    run_cmd: list[str] | str = cmd
    if os.name == "nt":
        kwargs["creationflags"] = _CREATE_NO_WINDOW
        # 对只读 /Query /XML 优先通过 chcp 65001 源头强制 UTF-8，无损保留任意跨代码页 Unicode 路径
        if len(cmd) >= 5 and cmd[0].lower() == "schtasks" and "/XML" in cmd:
            cmdline = f"chcp 65001>nul & {subprocess.list2cmdline(cmd)}"
            try:
                raw = subprocess.run(["cmd.exe", "/d", "/c", cmdline], **kwargs)
                return subprocess.CompletedProcess(
                    args=cmd,
                    returncode=raw.returncode,
                    stdout=_decode_console_bytes(raw.stdout),
                    stderr=_decode_console_bytes(raw.stderr),
                )
            except OSError:
                pass
    raw = subprocess.run(run_cmd, **kwargs)
    return subprocess.CompletedProcess(
        args=raw.args,
        returncode=raw.returncode,
        stdout=_decode_console_bytes(raw.stdout),
        stderr=_decode_console_bytes(raw.stderr),
    )


def build_task_xml(
    *,
    command: str,
    arguments: str = "--backend",
    user_id: str = "",
) -> str:
    """构建 Windows Task Scheduler 1.2 XML（UTF-16 声明，登录触发 + 最高权限 + 允许按需启动）。"""
    uid = str(user_id or _current_user_id() or "").strip()
    uid_tag = f"\n      <UserId>{_xml_escape(uid)}</UserId>" if uid else ""
    args_tag = (
        f"\n      <Arguments>{_xml_escape(str(arguments))}</Arguments>"
        if str(arguments or "").strip()
        else ""
    )
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        "  <Triggers>\n"
        "    <LogonTrigger>\n"
        f"      <Enabled>true</Enabled>{uid_tag}\n"
        "    </LogonTrigger>\n"
        "  </Triggers>\n"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        f"{uid_tag}\n"
        "      <LogonType>InteractiveToken</LogonType>\n"
        "      <RunLevel>HighestAvailable</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <AllowHardTerminate>true</AllowHardTerminate>\n"
        "    <StartWhenAvailable>false</StartWhenAvailable>\n"
        "    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\n"
        "    <AllowStartOnDemand>true</AllowStartOnDemand>\n"
        "    <Enabled>true</Enabled>\n"
        "    <Hidden>false</Hidden>\n"
        "    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\n"
        "  </Settings>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        f"      <Command>{_xml_escape(str(command))}</Command>{args_tag}\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )


def parse_task_xml(xml_text: str) -> dict[str, Any]:
    """解析 schtasks /Query /XML 返回的计划任务 XML。

    Windows 导出 XML 时会省略等于默认值的 ``<Enabled>true</Enabled>``，
    因此缺少该节点时必须按启用（True）处理，只有显式 ``false`` 才判禁用。
    """
    text = str(xml_text or "").lstrip("\ufeff").strip()
    root = ET.fromstring(text)
    cmd = (root.findtext(".//t:Actions/t:Exec/t:Command", namespaces=_TASK_NS) or "").strip()
    args = (root.findtext(".//t:Actions/t:Exec/t:Arguments", namespaces=_TASK_NS) or "").strip()
    run_level = (root.findtext(".//t:Principals/t:Principal/t:RunLevel", namespaces=_TASK_NS) or "").strip()
    enabled_raw = root.findtext(".//t:Settings/t:Enabled", namespaces=_TASK_NS)
    enabled = True if enabled_raw is None else (enabled_raw.strip().lower() != "false")
    has_logon = root.find(".//t:Triggers/t:LogonTrigger", namespaces=_TASK_NS) is not None
    return {
        "command": cmd,
        "arguments": args,
        "run_level": run_level,
        "highest_privileges": run_level.lower() == "highestavailable",
        "enabled": enabled,
        "has_logon_trigger": has_logon,
    }


def _same_exec_target(
    reg_cmd: str, reg_args: str, exp_cmd: str, exp_args: str
) -> bool:
    c1 = os.path.normcase(os.path.abspath(reg_cmd.strip().strip('"'))) if reg_cmd.strip() else ""
    c2 = os.path.normcase(os.path.abspath(exp_cmd.strip().strip('"'))) if exp_cmd.strip() else ""
    if c1 != c2:
        return False
    return str(reg_args or "").strip().lower() == str(exp_args or "").strip().lower()


def query_task_status(
    *,
    task_name: str = DEFAULT_TASK_NAME,
    expected_command: str | None = None,
    expected_arguments: str | None = None,
) -> dict[str, Any]:
    """查询任务计划当前真实状态，并比对程序位置是否发生路径漂移。"""
    def_cmd, def_args = default_launch_target()
    exp_cmd = def_cmd if expected_command is None else str(expected_command)
    exp_args = def_args if expected_arguments is None else str(expected_arguments)
    base: dict[str, Any] = {
        "supported": os.name == "nt",
        "is_admin": _is_admin(),
        "task_name": str(task_name or DEFAULT_TASK_NAME),
        "installed": False,
        "enabled": False,
        "highest_privileges": False,
        "registered_command": "",
        "registered_arguments": "",
        "expected_command": exp_cmd,
        "expected_arguments": exp_args,
        "path_mismatch": False,
    }
    if os.name != "nt":
        return base
    try:
        res = _run_schtasks(["schtasks", "/Query", "/TN", base["task_name"], "/XML"])
    except Exception as exc:  # noqa: BLE001
        applog.warn(f"query scheduled task failed: {exc}")
        return base
    if res.returncode != 0 or not (res.stdout or "").strip():
        return base
    try:
        parsed = parse_task_xml(res.stdout)
    except Exception as exc:  # noqa: BLE001
        applog.warn(f"parse scheduled task xml failed: {exc}")
        return base
    base.update(
        {
            "installed": True,
            "enabled": bool(parsed["enabled"]),
            "highest_privileges": bool(parsed["highest_privileges"]),
            "registered_command": parsed["command"],
            "registered_arguments": parsed["arguments"],
            "path_mismatch": not _same_exec_target(
                parsed["command"], parsed["arguments"], exp_cmd, exp_args
            ),
        }
    )
    return base


def register_background_task(
    *,
    task_name: str = DEFAULT_TASK_NAME,
    command: str | None = None,
    arguments: str | None = None,
) -> dict[str, Any]:
    """在用户显式确认后登记或更新开机自启任务计划，并在写入后立即回查验真。"""
    tn = str(task_name or DEFAULT_TASK_NAME)
    def_cmd, def_args = default_launch_target()
    cmd_path = def_cmd if command is None else str(command)
    cmd_args = def_args if arguments is None else str(arguments)

    if os.name != "nt":
        return {
            "ok": False,
            "code": "UNSUPPORTED",
            "error": i18n.t("当前系统不支持 Windows 任务计划程序。", "Windows Task Scheduler is not supported on this OS."),
        }
    if not _is_admin():
        return {
            "ok": False,
            "code": "NOT_ADMIN",
            "error": i18n.t(
                "需要以管理员身份运行软件后才能登记开机自动启动任务。",
                "Run the app as administrator to register the auto-start task.",
            ),
        }

    xml_text = build_task_xml(command=cmd_path, arguments=cmd_args)
    tmp_path = os.path.join(
        tempfile.gettempdir(), f"wsmc_task_{os.getpid()}_{uuid.uuid4().hex}.xml"
    )
    try:
        with open(tmp_path, "w", encoding="utf-16") as fh:
            fh.write(xml_text)
        res = _run_schtasks(["schtasks", "/Create", "/TN", tn, "/XML", tmp_path, "/F"])
    except Exception as exc:  # noqa: BLE001
        applog.exception("register scheduled task failed", exc)
        return {
            "ok": False,
            "code": "CREATE_FAILED",
            "error": i18n.t(
                f"登记开机自动启动失败：{exc}", f"Failed to register auto-start task: {exc}"
            ),
        }
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        return {
            "ok": False,
            "code": "CREATE_FAILED",
            "error": i18n.t(
                f"登记开机自动启动未成功，可能被安全软件拦截：{detail}",
                f"Failed to register auto-start task (may be blocked by security software): {detail}",
            ),
        }

    # 事后回查验真：防安全软件静默吞掉登记导致假成功
    status = query_task_status(
        task_name=tn, expected_command=cmd_path, expected_arguments=cmd_args
    )
    verified = bool(
        status.get("installed")
        and status.get("enabled")
        and status.get("highest_privileges")
        and not status.get("path_mismatch")
    )
    if not verified:
        return {
            "ok": False,
            "verified": False,
            "code": "VERIFY_FAILED",
            "error": i18n.t(
                "任务计划回查未生效，可能已被安全软件拦截，请检查安全软件拦截记录。",
                "Task registration could not be verified and may have been blocked by security software.",
            ),
            "status": status,
        }
    applog.info(f"scheduled task registered and verified | task={tn}")
    return {"ok": True, "verified": True, "status": status}


def unregister_background_task(*, task_name: str = DEFAULT_TASK_NAME) -> dict[str, Any]:
    """移除已登记的开机自动启动任务计划并回查确认。"""
    tn = str(task_name or DEFAULT_TASK_NAME)
    if os.name != "nt":
        return {"ok": True, "removed": False, "status": query_task_status(task_name=tn)}

    before = query_task_status(task_name=tn)
    if not before.get("installed"):
        return {"ok": True, "removed": False, "status": before}

    try:
        res = _run_schtasks(["schtasks", "/Delete", "/TN", tn, "/F"])
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "code": "DELETE_FAILED",
            "error": i18n.t(
                f"移除开机自动启动失败：{exc}", f"Failed to remove auto-start task: {exc}"
            ),
        }

    after = query_task_status(task_name=tn)
    if after.get("installed"):
        detail = (res.stderr or res.stdout or "").strip()
        return {
            "ok": False,
            "code": "DELETE_FAILED",
            "error": i18n.t(
                f"任务计划未能移除，请确认管理员权限或手动在任务计划程序中删除：{detail}",
                f"Failed to remove scheduled task: {detail}",
            ),
            "status": after,
        }
    applog.info(f"scheduled task removed | task={tn}")
    return {"ok": True, "removed": True, "status": after}


def trigger_background_task(*, task_name: str = DEFAULT_TASK_NAME) -> dict[str, Any]:
    """按需触发已登记的任务计划。"""
    tn = str(task_name or DEFAULT_TASK_NAME)
    if os.name != "nt":
        return {"ok": False, "code": "UNSUPPORTED"}
    try:
        res = _run_schtasks(["schtasks", "/Run", "/TN", tn])
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "code": "RUN_FAILED", "error": str(exc)}
    if res.returncode != 0:
        return {
            "ok": False,
            "code": "RUN_FAILED",
            "error": (res.stderr or res.stdout or "").strip(),
        }
    return {"ok": True}
