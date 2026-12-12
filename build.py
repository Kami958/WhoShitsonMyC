"""打包脚本 —— 产出带版本号的单文件版：

  dist/wsmc-v{version}.exe

依赖系统已安装的 WebView2 运行时；缺失时程序启动会弹窗引导安装。
打包成功后会删掉 build/ 与 *.spec 中间产物，只保留 dist/。

用法：
    python build.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
APP_NAME = "wsmc"

# 与 version.py 保持一致；真正进程序的版本由 app 直接 import version。
try:
    from version import __version__ as APP_VERSION
except ImportError:  # pragma: no cover
    print("Lost of version info")
    exit(1)

DIST_DIR = os.path.join(ROOT, "dist")

# 正式包用不到的依赖：PyInstaller 会因 pywebview/bottle/pythonnet 的可选 import
# 把 cryptography、gevent、Tcl/Tk、setuptools 等一并打进 onefile，体积膨胀约 10MB。
# 本程序：WebView2 + 本地文件 UI，无 SSL 自签、无 gevent 服务端、无 tk 对话框。
_EXCLUDES = [
    "dev",  # 开发期计时/探测；运行时 sys.frozen 也会禁用
    # SSL 自签证书（pywebview 可选）→ 连带 OpenSSL DLL / rust 扩展
    "cryptography",
    "cryptography.hazmat",
    "cryptography.x509",
    "bcrypt",
    # bottle 可选 server 适配器
    "gevent",
    "geventwebsocket",
    "greenlet",
    # 非必需第三方 HTTP 栈（检查更新走 stdlib urllib）
    "httpx",
    "httpcore",
    "h11",
    "anyio",
    "sniffio",
    "certifi",
    # GUI 无关（界面是 WebView2）
    "tkinter",
    "_tkinter",
    "turtle",
    # 打包/安装工具链被 pythonnet 等间接拉入
    # 注意：3.12 下不要排除 distutils。
    # 标准库已移除 distutils，但 PyInstaller 的 hook-distutils 仍可能对
    # 该名字做 alias；若先 --exclude-module distutils，会在分析阶段炸掉。
    "setuptools",
    "pkg_resources",
    "wheel",
    "pip",
    # 标准库调试/测试/文档（Analysis 偶发扫入）
    "test",
    "unittest",
    "pydoc",
    "pydoc_data",
    "doctest",
    "pdb",
    "lib2to3",
    "xmlrpc",
    # 已替换为纯 Win32 + WebView2 原生外壳，彻底剔除 pywebview / pythonnet / .NET 桥接链
    "webview",
    "pythonnet",
    "clr",
    "clr_loader",
    "bottle",
    "proxy_tools",
    "cffi",
    "pycparser",
    "typing_extensions",
]


def _build_common(excludes: list[str], *, web_src: str | None = None) -> list[str]:
    web_path = web_src or os.path.join(ROOT, "web")
    web_v2_path = os.path.join(ROOT, "web_v2")
    web_shared_path = os.path.join(ROOT, "web_shared")
    wv2_loader = os.path.join(
        ROOT, "assets", "webview2", "win-x64", "WebView2Loader.dll"
    )
    common = [
        "--noconfirm",
        "--windowed",
        "--onefile",
        "--name", APP_NAME,
        "--icon", "logo.ico",
        "--add-data", f"{web_path};web",
        "--add-data", "logo.ico;.",
    ]
    if os.path.isdir(web_v2_path):
        common.extend(("--add-data", f"{web_v2_path};web_v2"))
    if os.path.isdir(web_shared_path):
        common.extend(("--add-data", f"{web_shared_path};web_shared"))
    if os.path.isfile(wv2_loader):
        common.extend(("--add-data", f"{wv2_loader};assets/webview2/win-x64"))
    for mod in excludes:
        common.extend(("--exclude-module", mod))
    return common


def _cleanup_intermediates() -> None:
    """删除 PyInstaller 中间产物，只保留 dist/。"""
    build_dir = os.path.join(ROOT, "build")
    if os.path.isdir(build_dir):
        shutil.rmtree(build_dir, ignore_errors=True)
        print("已删除 build/")

    for name in (f"{APP_NAME}.spec", f"{APP_NAME}.spec.bak"):
        path = os.path.join(ROOT, name)
        if os.path.isfile(path):
            try:
                os.remove(path)
                print(f"已删除 {name}")
            except OSError as exc:
                print(f"删除 {name} 失败: {exc}", file=sys.stderr)


def _ensure_conda_dll_path() -> None:
    """让 PyInstaller 能解析 conda 扩展依赖的原生 DLL。

    miniconda/anaconda 下 pyexpat.pyd、_sqlite3.pyd 等依赖
    ``<prefix>/Library/bin`` 里的 libexpat.dll、sqlite3.dll 等；
    该目录不在 PATH 时，Analysis 会报 Library not found，
    打出的 onefile 启动即 ``DLL load failed while importing pyexpat``。
    """
    candidates: list[str] = []
    for prefix in (sys.prefix, getattr(sys, "base_prefix", sys.prefix)):
        for rel in (("Library", "bin"), ("DLLs",), ("Library", "usr", "bin")):
            d = os.path.join(prefix, *rel)
            if os.path.isdir(d) and d not in candidates:
                candidates.append(d)

    if not candidates:
        return

    parts = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    changed = False
    for d in reversed(candidates):
        if d not in parts:
            parts.insert(0, d)
            changed = True
    if changed:
        os.environ["PATH"] = os.pathsep.join(parts)
        print("已将 conda DLL 目录加入 PATH：")
        for d in candidates:
            print(f"  {d}")


def _rename_with_version() -> str:
    """把 dist 下的原始 exe 改成带版本后缀；返回最终文件名。"""
    raw_exe = os.path.join(DIST_DIR, f"{APP_NAME}.exe")
    basename = f"{APP_NAME}-v{APP_VERSION}"
    versioned_exe = os.path.join(DIST_DIR, f"{basename}.exe")

    if not os.path.isfile(raw_exe):
        sys.exit(f"打包结果不存在：{raw_exe}")

    # 同版本已存在则覆盖，避免 rename 失败。
    if os.path.isfile(versioned_exe):
        try:
            os.remove(versioned_exe)
        except OSError as exc:
            sys.exit(f"无法覆盖旧文件 {versioned_exe}：{exc}")

    try:
        os.replace(raw_exe, versioned_exe)
    except OSError as exc:
        sys.exit(f"重命名失败：{exc}")

    return f"{basename}.exe"


def _ensure_free_threaded_python() -> None:
    """正式打包必须使用 Python 3.14+ 无锁（free-threaded）解释器，确保 MFT 多线程解析满速运行。"""
    gil_fn = getattr(sys, "_is_gil_enabled", None)
    gil_enabled = True if gil_fn is None else bool(gil_fn())
    if sys.version_info < (3, 14) or gil_enabled:
        sys.exit(
            "打包终止：当前 Python 解释器不是 Python 3.14+ 无锁（free-threaded）环境，"
            f"版本={sys.version.split()[0]}，GIL={'开启' if gil_enabled else '关闭'}。\n"
            "请切换到 Python 3.14t 无锁环境后再执行 build.py。"
        )


def main() -> None:
    _ensure_free_threaded_python()
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        sys.exit("未找到 PyInstaller，请先执行：pip install pyinstaller")

    print(f"==> 打包图形界面版 v{APP_VERSION}（依赖系统 WebView2）...")
    _ensure_conda_dll_path()
    common = _build_common(list(_EXCLUDES))
    cmd = [sys.executable, "-m", "PyInstaller", *common, "app.py"]
    try:
        # 继承已补齐 PATH 的环境，避免子进程丢 conda Library/bin。
        subprocess.run(cmd, cwd=ROOT, check=True, env=os.environ.copy())
    except subprocess.CalledProcessError as exc:
        sys.exit(exc.returncode)

    _cleanup_intermediates()
    final_name = _rename_with_version()
    print(f"完成 -> dist/{final_name}")


if __name__ == "__main__":
    main()
