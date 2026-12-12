"""目录遍历线程数的本机实测（兼容重导出，实现已下沉至 :mod:`core.perf_probe`）。"""

from core.perf_probe import (
    DIR_PROBE_GAP,
    DIR_PROBE_LEVELS,
    DIR_PROBE_MAX_SECONDS,
    DIR_PROBE_SAMPLE,
    DIR_PROBE_SECONDS,
    _probe_once,
    measure_dir_threads,
)

__all__ = [
    "DIR_PROBE_GAP",
    "DIR_PROBE_LEVELS",
    "DIR_PROBE_MAX_SECONDS",
    "DIR_PROBE_SAMPLE",
    "DIR_PROBE_SECONDS",
    "_probe_once",
    "measure_dir_threads",
]
