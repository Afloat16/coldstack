"""CPU budget for automatic process pools."""

import os
from pathlib import Path

_CGROUP = Path("/sys/fs/cgroup")
_MEMBERSHIP = Path("/proc/self/cgroup")


def _read(path):
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""


def _quota_files():
    v2 = v1 = Path(".")
    for line in _read(_MEMBERSHIP).splitlines():
        fields = line.split(":", 2)
        if len(fields) != 3:
            continue
        hierarchy, controllers, name = fields
        path = Path(name.lstrip("/"))
        if ".." in path.parts:
            continue
        if hierarchy == "0" and not controllers:
            v2 = path
        elif "cpu" in controllers.split(","):
            v1 = path

    for path in (v2, *v2.parents):
        yield _read(_CGROUP / path / "cpu.max").split()
    for mount in ("cpu", "cpu,cpuacct", "cpuacct,cpu"):
        for path in (v1, *v1.parents):
            folder = _CGROUP / mount / path
            quota = _read(folder / "cpu.cfs_quota_us")
            if quota:
                yield quota, _read(folder / "cpu.cfs_period_us")


def effective_cpu_count():
    """Use whole CPUs within both affinity and inherited quotas, with a floor of one."""
    try:
        count = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        count = os.cpu_count() or 1
    for fields in _quota_files():
        try:
            quota, period = map(int, fields)
        except ValueError:
            continue
        if quota > 0 and period > 0:
            count = min(count, quota // period)
    return max(1, count)
