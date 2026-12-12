"""匿名用户反馈与一次性 UI 偏好调研提交客户端（纯标准库，无第三方依赖）。

原则：
- 仅在用户主动点击提交时发起单次 HTTPS POST，绝不静默上报。
- 仅发送用户填写的表单字段以及基础软件元数据（app_version / ui_version / lang），
  不采集用户名、主机名或任何磁盘路径信息。
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any

from core import applog, i18n, store
from version import FEEDBACK_API_URL, __version__ as APP_VERSION, normalize_version

_ALLOWED_SURVEY_CHOICES = frozenset({"v2", "v1", "either"})
_ALLOWED_CATEGORIES = frozenset({"bug", "feature", "ui", "other"})
_ALLOWED_UI_VERSIONS = frozenset({"v1", "v2"})
_ALLOWED_LANGS = frozenset({"zh", "en"})

_MAX_REASON_LEN = 300
_MIN_MESSAGE_LEN = 2
_MAX_MESSAGE_LEN = 2000
_MAX_CONTACT_LEN = 120
_DEFAULT_TIMEOUT = 8.0


def _clean_text(raw: Any, max_len: int) -> str:
    if raw is None:
        return ""
    s = str(raw).strip()
    if len(s) > max_len:
        return s[:max_len]
    return s


def get_feedback_endpoint() -> str:
    override = (os.environ.get("WSMC_FEEDBACK_ENDPOINT") or "").strip()
    return override or FEEDBACK_API_URL


def submit_feedback(payload: dict[str, Any] | None, *, timeout: float = _DEFAULT_TIMEOUT) -> dict[str, Any]:
    """校验并向官方服务器提交用户反馈或一次性 UI 偏好投票。"""
    body = dict(payload or {})
    kind = str(body.get("kind") or "").strip().lower()
    current_ver = normalize_version(APP_VERSION) or APP_VERSION

    ui_ver_raw = str(body.get("ui_version") or store.get_ui_version() or "v2").strip().lower()
    ui_ver = ui_ver_raw if ui_ver_raw in _ALLOWED_UI_VERSIONS else "v2"
    lang_raw = str(body.get("lang") or store.get_lang() or i18n.get_lang() or "zh").strip().lower()
    lang = lang_raw if lang_raw in _ALLOWED_LANGS else "zh"

    out_payload: dict[str, Any] = {
        "kind": kind,
        "app_version": current_ver,
        "ui_version": ui_ver,
        "lang": lang,
    }

    if kind == "ui_survey":
        choice = str(body.get("choice") or "").strip().lower()
        if choice not in _ALLOWED_SURVEY_CHOICES:
            return {
                "ok": False,
                "code": "INVALID_CHOICE",
                "error": i18n.t("请先选择一个界面偏好选项", "Please select a UI preference option first"),
            }
        survey = _clean_text(body.get("survey") or "ui_v1", 32) or "ui_v1"
        reason = _clean_text(body.get("reason"), _MAX_REASON_LEN)
        out_payload.update({"survey": survey, "choice": choice, "reason": reason})
    elif kind == "general":
        cat_raw = str(body.get("category") or "other").strip().lower()
        category = cat_raw if cat_raw in _ALLOWED_CATEGORIES else "other"
        message = _clean_text(body.get("message"), _MAX_MESSAGE_LEN)
        if len(message) < _MIN_MESSAGE_LEN:
            return {
                "ok": False,
                "code": "MESSAGE_TOO_SHORT",
                "error": i18n.t("请填写至少 2 个字的反馈内容", "Please enter at least 2 characters of feedback"),
            }
        contact = _clean_text(body.get("contact"), _MAX_CONTACT_LEN)
        out_payload.update({"category": category, "message": message, "contact": contact})
    else:
        return {
            "ok": False,
            "code": "INVALID_KIND",
            "error": i18n.t("无效的反馈类型", "Invalid feedback type"),
        }

    endpoint = get_feedback_endpoint()
    raw_bytes = json.dumps(out_payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=raw_bytes,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "User-Agent": f"WhoShitsOnMyC/{current_ver}",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            resp_raw = resp.read()
            status_code = getattr(resp, "status", 200)
    except urllib.error.HTTPError as exc:
        err_code = f"HTTP_{exc.code}"
        if exc.code == 429:
            msg = i18n.t(
                "提交过于频繁，请稍后再试",
                "Too many submissions; please try again later",
            )
            err_code = "RATE_LIMITED"
        else:
            msg = i18n.t(
                f"反馈提交失败（HTTP {exc.code}），请稍后重试",
                f"Failed to submit feedback (HTTP {exc.code}); please try again later",
            )
        applog.warn(f"submit_feedback HTTP error | kind={kind} status={exc.code}")
        return {"ok": False, "code": err_code, "error": msg}
    except urllib.error.URLError as exc:
        applog.warn(f"submit_feedback network error | kind={kind} err={exc.reason}")
        return {
            "ok": False,
            "code": "NETWORK_ERROR",
            "error": i18n.t(
                "网络不可用或无法连接反馈服务器，请稍后重试",
                "Network unavailable or feedback server unreachable; please try again later",
            ),
        }
    except TimeoutError:
        applog.warn(f"submit_feedback timeout | kind={kind}")
        return {
            "ok": False,
            "code": "TIMEOUT",
            "error": i18n.t(
                "提交反馈超时，请检查网络后重试",
                "Feedback submission timed out; please check your connection and retry",
            ),
        }
    except OSError as exc:
        applog.warn(f"submit_feedback os error | kind={kind} err={exc}")
        return {
            "ok": False,
            "code": "NETWORK_ERROR",
            "error": i18n.t(
                f"反馈提交失败：{exc}",
                f"Failed to submit feedback: {exc}",
            ),
        }

    resp_data: dict[str, Any] = {}
    if resp_raw:
        try:
            parsed = json.loads(resp_raw.decode("utf-8"))
            if isinstance(parsed, dict):
                resp_data = parsed
        except (UnicodeError, ValueError):
            resp_data = {}

    if status_code not in (200, 201, 204) or resp_data.get("ok") is False:
        return {
            "ok": False,
            "code": str(resp_data.get("code") or f"HTTP_{status_code}"),
            "error": str(
                resp_data.get("message")
                or i18n.t("反馈服务器返回异常，请稍后重试", "Feedback server returned an error; please try again")
            ),
        }

    result: dict[str, Any] = {"ok": True, "kind": kind}
    if kind == "ui_survey":
        try:
            store.set_ui_feedback_v1_done(True, rollback_on_oserror=False)
        except OSError as exc:
            applog.warn(f"set_ui_feedback_v1_done persist failed: {exc}")
        result["ui_feedback_v1_done"] = True
        result["choice"] = out_payload["choice"]
    else:
        result["category"] = out_payload["category"]
        if "id" in resp_data:
            result["id"] = resp_data["id"]

    applog.info(f"submit_feedback ok | kind={kind}")
    return result
