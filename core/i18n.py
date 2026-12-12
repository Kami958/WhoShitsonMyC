"""界面语言状态（中/英）。

全程序（前端与后端）共享同一个语言值：前端启动时按系统语言判定，
经 ``Api.set_language`` 同步到这里；后端各处会冒泡到界面的报错用
:func:`t` 取对应语言的文案。默认英文——中文系统会在启动时被切回中文。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TypeVar

_T = TypeVar("_T")
_LANG = "en"
_LANG_CTX: ContextVar[str | None] = ContextVar("wsmc_lang", default=None)


def _normalize_lang(lang: str | None) -> str:
    return "zh" if lang == "zh" else "en"


def set_lang(lang: str) -> None:
    """设置全局默认界面语言；只认 ``"zh"`` 与 ``"en"``，其余一律按英文。"""
    global _LANG
    _LANG = _normalize_lang(lang)


def get_lang() -> str:
    """返回当前生效语言（优先读取请求上下文，否则回落全局语言）。"""
    scoped = _LANG_CTX.get()
    if scoped is not None:
        return scoped
    return _LANG


@contextmanager
def lang_scope(lang: str | None) -> Iterator[str]:
    """在当前执行上下文内临时覆盖语言，退出时还原，绝不污染全局语言。"""
    if not lang:
        yield get_lang()
        return
    norm = _normalize_lang(lang)
    token = _LANG_CTX.set(norm)
    try:
        yield norm
    finally:
        _LANG_CTX.reset(token)


def run_in_lang(lang: str | None, fn: Callable[..., _T], *args, **kwargs) -> _T:
    """在指定语言上下文中执行回调（供后台线程显式继承请求语言）。"""
    with lang_scope(lang):
        return fn(*args, **kwargs)


def t(zh: str, en: str) -> str:
    """按当前生效语言在中/英文案之间二选一。"""
    return zh if get_lang() == "zh" else en


def detect_system_lang() -> str:
    """探测操作系统界面语言：中文返回 ``"zh"``，其余返回 ``"en"``。"""
    import locale
    import os

    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetUserDefaultUILanguage.argtypes = []
            kernel32.GetUserDefaultUILanguage.restype = ctypes.c_ushort
            lcid = int(kernel32.GetUserDefaultUILanguage() or 0)
            if (lcid & 0x3FF) == 0x04:  # LANG_CHINESE
                return "zh"
            if lcid:
                return "en"
        except Exception:  # noqa: BLE001
            pass
    try:
        loc = locale.getlocale()[0] or ""
        if str(loc).lower().startswith(("zh", "chinese")):
            return "zh"
    except Exception:  # noqa: BLE001
        pass
    return "en"
