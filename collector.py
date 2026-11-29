"""主机指标采集层。

只依赖 Python 标准库与 Linux 的 /proc、/sys 接口，不引入第三方包，因此：
* 可以在 AstrBot 进程内安全调用（所有采集都放进线程，不阻塞事件循环）；
* 可以脱离 AstrBot 单独导入测试。

本模块负责 I/O 与快照编排：纯 /proc 文本解析集中在 ``parsers.py``
（``parse_*`` / ``compute_memory`` 只接收文本、不接触文件系统与时钟），
本模块的函数通过读取文件后调用它们实现，并重新导出这些公开名字以保持兼容。

单项指标采集失败时只记录到 ``errors``，不影响其它指标。
"""

from __future__ import annotations

import asyncio
import logging
import os
import platform
import re
import shutil
import socket
import struct
import subprocess
import time
from typing import Any, Callable

# 纯 /proc 文本解析已拆到 parsers.py，本模块只保留 I/O 与编排。
# 这些名字同时重新导出，保证 ``collector.<name>`` 仍然可用（向后兼容）。
try:  # 以插件包方式导入（AstrBot 运行时、包内单测）
    from .parsers import (
        SECTOR_SIZE,
        VIRTUAL_DISK_RE,
        VIRTUAL_IFACE_PREFIXES,
        WHOLE_DISK_RE,
        compute_memory,
        decode_mount_field,
        parse_connection_text,
        parse_cpu_times,
        parse_diskstats,
        parse_meminfo,
        parse_net_dev,
        sanitize_field,
    )
except ImportError:  # 单测按文件路径单独加载 collector.py 时没有包上下文
    import importlib.util as _importlib_util
    import sys as _sys

    _PARSERS_NAME = "_host_monitor_parsers"
    _PARSERS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "parsers.py")
    _parsers_spec = _importlib_util.spec_from_file_location(_PARSERS_NAME, _PARSERS_PATH)
    if _parsers_spec is None or _parsers_spec.loader is None:  # pragma: no cover
        raise ImportError(f"无法加载 parsers.py: {_PARSERS_PATH}") from None
    _parsers_module = _importlib_util.module_from_spec(_parsers_spec)
    _sys.modules[_PARSERS_NAME] = _parsers_module
    _parsers_spec.loader.exec_module(_parsers_module)
    from _host_monitor_parsers import (  # type: ignore[import-not-found]  # noqa: E402
        SECTOR_SIZE,
        VIRTUAL_DISK_RE,
        VIRTUAL_IFACE_PREFIXES,
        WHOLE_DISK_RE,
        compute_memory,
        decode_mount_field,
        parse_connection_text,
        parse_cpu_times,
        parse_diskstats,
        parse_meminfo,
        parse_net_dev,
        sanitize_field,
    )

try:  # fcntl 仅 Linux 提供；非 Linux 平台导入本模块时不应失败
    import fcntl  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - 非 Linux 环境
    fcntl = None  # type: ignore[assignment]

try:  # pwd 仅 Unix 提供；模块在非 Linux 环境也应能导入（便于开发/单测）
    import pwd  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - 非 Linux 环境
    pwd = None  # type: ignore[assignment]

logger = logging.getLogger("astrbot")

# 当前解释器所在平台是否为 Linux；非 Linux 下 /proc、/sys 采集不可用，
# 仅供调用方判断，本模块所有采集函数自身都已按“读不到即 None/默认值”兜底。
IS_LINUX = platform.system() == "Linux"

BYTE_UNITS = ("B", "KiB", "MiB", "GiB", "TiB", "PiB")

CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
PAGE_SIZE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
# 扇区大小 / 网卡与磁盘设备的识别规则属于纯解析常量，定义在 parsers.py，
# 由本模块顶部重新导出：SECTOR_SIZE、WHOLE_DISK_RE、VIRTUAL_DISK_RE、
# VIRTUAL_IFACE_PREFIXES。

PROC_STAT = "/proc/stat"
PROC_MEMINFO = "/proc/meminfo"
PROC_MOUNTS = "/proc/mounts"
PROC_NET_DEV = "/proc/net/dev"
PROC_DISKSTATS = "/proc/diskstats"
PROC_UPTIME = "/proc/uptime"
PROC_CPUINFO = "/proc/cpuinfo"
PROC_VERSION = "/proc/version"
OS_RELEASE = "/etc/os-release"
SYS_THERMAL = "/sys/class/thermal"
SYS_POWER_SUPPLY = "/sys/class/power_supply"
SYS_NET = "/sys/class/net"

# cgroup 资源限制：容器内 /proc/meminfo、/proc/cpuinfo 反映的是宿主机口径，
# 只有 cgroup 文件才代表容器实际可用的内存 / CPU 配额
CGROUP_V2_MEMORY_MAX = "/sys/fs/cgroup/memory.max"
CGROUP_V2_MEMORY_CURRENT = "/sys/fs/cgroup/memory.current"
CGROUP_V2_CPU_MAX = "/sys/fs/cgroup/cpu.max"
CGROUP_V1_MEMORY_LIMIT = "/sys/fs/cgroup/memory/memory.limit_in_bytes"
CGROUP_V1_MEMORY_USAGE = "/sys/fs/cgroup/memory/memory.usage_in_bytes"
CGROUP_V1_CPU_QUOTA = "/sys/fs/cgroup/cpu/cpu.cfs_quota_us"
CGROUP_V1_CPU_PERIOD = "/sys/fs/cgroup/cpu/cpu.cfs_period_us"
# cgroup v1 用接近 ULONG_MAX 的哨兵值表示“无限制”（通常 9223372036854771712），
# 超过该阈值一律视为未设限，避免把天文数字当成真实内存上限
CGROUP_UNLIMITED_BYTES = 1 << 60

# 伪文件系统 / 与主机容量无关的挂载，不参与磁盘统计
EXCLUDED_FS = {
    "sysfs", "proc", "devtmpfs", "devpts", "tmpfs", "cgroup", "cgroup2", "pstore",
    "bpf", "autofs", "hugetlbfs", "mqueue", "debugfs", "tracefs", "fusectl",
    "configfs", "binfmt_misc", "securityfs", "squashfs", "ramfs", "nsfs",
    "efivarfs", "overlay", "fuse.gvfsd-fuse", "fuse.portal", "rpc_pipefs",
    "nfsd", "selinuxfs",
}
# 网络 / 分布式文件系统：服务端无响应时 statvfs 可能永久阻塞（D 状态），
# 若在持有全局快照锁时发生会卡死所有命令，因此这些挂载只按 /proc/mounts
# 信息上报（容量字段为 0），绝不调用 statvfs。
NETWORK_FS = {
    "nfs", "nfs4", "cifs", "smb3", "smbfs", "afs", "9p",
    "glusterfs", "ceph", "cephfs", "sshfs", "lustre",
    "davfs2", "webdav",
}
NETWORK_FS_PREFIX = "fuse."  # fuse.sshfs / fuse.rclone 等 FUSE 网络挂载
# 这些挂载点属于 snap / docker 内部，不是用户可管理的分区
EXCLUDED_MOUNT_PREFIXES = ("/snap", "/var/lib/docker/rootfs", "/var/lib/kubelet")
# loop / 光驱 / 内存盘设备
EXCLUDED_DEVICE_RE = re.compile(r"^/dev/(loop|ram|sr|fd|zram|nbd)")
# 网卡 / 整盘设备的识别规则（VIRTUAL_IFACE_PREFIXES、WHOLE_DISK_RE、
# VIRTUAL_DISK_RE）随解析逻辑移到 parsers.py，此处通过顶部导入重新导出。


# --------------------------------------------------------------------------- #
# 通用格式化 / 读取工具
# --------------------------------------------------------------------------- #
def human_bytes(num: float, precision: int = 2) -> str:
    """字节数格式化为可读字符串，例如 1536 -> "1.50KiB"。"""
    value = float(max(num, 0))
    index = 0
    while value >= 1024 and index < len(BYTE_UNITS) - 1:
        value /= 1024
        index += 1
    if index == 0:
        return f"{int(value)}B"
    return f"{value:.{precision}f}{BYTE_UNITS[index]}"


def human_rate(bytes_per_second: float) -> str:
    """网络 / 磁盘速率，例如 "1.50MiB/s"。"""
    return f"{human_bytes(bytes_per_second)}/s"


def format_duration(seconds: float) -> str:
    """秒 -> "3天2小时15分钟" 形式。"""
    total = int(max(seconds, 0))
    days, remainder = divmod(total, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes = remainder // 60
    parts = []
    if days:
        parts.append(f"{days}天")
    if hours:
        parts.append(f"{hours}小时")
    parts.append(f"{minutes}分钟")
    return "".join(parts)


def format_uptime_dhms(seconds: float) -> str:
    """秒 -> "15天06小时00分钟52秒" 形式（紧凑报告的开机时长专用）。"""
    total = int(max(seconds, 0))
    days, remainder = divmod(total, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{days}天{hours:02d}小时{minutes:02d}分钟{secs:02d}秒"


def read_text(path: str) -> str:
    with open(path, encoding="utf-8", errors="replace") as handle:
        return handle.read()


def sanitize_process_name(name: str, limit: int = 120) -> str:
    """清理进程名中的控制字符，避免破坏文本报告格式。"""
    cleaned = "".join(char if char.isprintable() else "?" for char in str(name))
    return cleaned.strip()[:limit] or "?"


def read_int(path: str) -> int | None:
    try:
        return int(read_text(path).strip())
    except (OSError, ValueError):
        return None


def run_command(
    command: list[str],
    timeout: float = 3.0,
    errors: _Errors | None = None,
    label: str = "",
) -> str | None:
    """执行外部命令；失败时返回 None（不抛异常）。

    命令不存在视为“功能不可用”，直接返回 None；命令存在但执行失败
    （超时 / 非零退出 / 系统错误）时同样返回 None，但传入 ``errors``
    会把原因记录下来，便于在报告的采集错误中暴露。
    """
    name = label or command[0]
    binary = shutil.which(command[0])
    if not binary:
        return None
    try:
        completed = subprocess.run(
            [binary, *command[1:]],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("外部命令失败 %r: %s", command, exc)
        if errors is not None:
            errors.items.append(f"{name}: {exc}")
        return None
    if completed.returncode != 0:
        detail = (completed.stderr or "").strip()[:200]
        logger.debug("外部命令返回非零 %r: %s", command, detail)
        if errors is not None:
            errors.items.append(f"{name}: 退出码 {completed.returncode} {detail}".rstrip())
        return None
    output = (completed.stdout or "").strip()
    return output or None


class _Errors:
    """收集单项采集失败信息，避免单点异常影响整份报告。"""

    def __init__(self) -> None:
        self.items: list[str] = []

    def call(self, label: str, func: Callable, default: Any, *args, **kwargs) -> Any:
        try:
            return func(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - 单项失败不应中断整体采集
            logger.warning("主机状态采集失败 [%s]: %s", label, exc)
            self.items.append(f"{label}: {exc}")
            return default


# --------------------------------------------------------------------------- #
# 静态信息：主机 / 系统 / CPU / 硬件
# --------------------------------------------------------------------------- #
def collect_host() -> dict[str, Any]:
    """主机与操作系统信息。"""
    host: dict[str, Any] = {
        "os": "",
        "kernel": platform.release(),
        "arch": platform.machine(),
        "vendor": "",
        "product": "",
        "bios": "",
        "virtualization": "",
        "python": platform.python_version(),
    }
    try:
        for line in read_text(OS_RELEASE).splitlines():
            if line.startswith("PRETTY_NAME="):
                host["os"] = line.split("=", 1)[1].strip().strip('"')
                break
    except OSError:
        pass
    if not host["os"]:
        host["os"] = platform.system()

    dmi_base = "/sys/class/dmi/id"
    for key, filename in (
        ("vendor", "sys_vendor"),
        ("product", "product_name"),
        ("bios", "bios_version"),
    ):
        try:
            value = read_text(os.path.join(dmi_base, filename)).strip()
            host[key] = "" if value.lower() in ("none", "not specified") else value
        except OSError:
            pass

    # 优先根据 DMI 厂商识别具体虚拟化类型，再回退到通用 hypervisor 标志。
    hint = f"{host['vendor']} {host['product']}".lower()
    for marker, label in (
        ("kvm", "KVM 虚拟机"),
        ("qemu", "QEMU 虚拟机"),
        ("vmware", "VMware 虚拟机"),
        ("virtualbox", "VirtualBox 虚拟机"),
        ("innotek", "VirtualBox 虚拟机"),
        ("xen", "Xen 虚拟机"),
        ("openstack", "OpenStack 云主机"),
        ("amazon", "AWS 云主机"),
        ("alibaba", "阿里云主机"),
        ("tencent", "腾讯云主机"),
        ("microsoft", "Azure 云主机"),
    ):
        if marker in hint:
            host["virtualization"] = label
            break
    if not host["virtualization"]:
        try:
            cpuinfo = read_text(PROC_CPUINFO).lower()
            if "hypervisor" in cpuinfo:
                host["virtualization"] = "虚拟化环境"
        except OSError:
            pass
    return host


def collect_scope(host: dict[str, Any] | None = None) -> dict[str, str]:
    """标识当前数据来自宿主机还是容器，避免混淆监控口径。"""
    in_container = os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")
    if not in_container:
        try:
            cgroup = read_text("/proc/1/cgroup").lower()
            in_container = any(marker in cgroup for marker in ("docker", "kubepods", "containerd", "lxc"))
        except OSError:
            pass
    virtualization = (host or {}).get("virtualization") or ""
    if in_container:
        return {"mode": "container", "label": "容器"}
    label = f"宿主机（{virtualization}）" if virtualization else "宿主机"
    return {"mode": "host", "label": label}


def collect_cpu_static() -> dict[str, Any]:
    """CPU 型号、物理/逻辑核心数、当前频率。"""
    info = {
        "model": "",
        "logical_cores": 0,
        "physical_cores": 0,
        "mhz": 0.0,
        "cache_kb": 0,
    }
    logical = 0
    pairs: set[tuple[str, str]] = set()
    mhz_values: list[float] = []
    physical_id = core_id = ""
    try:
        for line in read_text(PROC_CPUINFO).splitlines():
            key, _, value = line.partition(":")
            key = key.strip()
            value = value.strip()
            if key == "processor":
                logical += 1
                physical_id = core_id = ""
            elif key in ("model name", "Model", "Hardware"):
                if not info["model"]:
                    info["model"] = value
            elif key == "physical id":
                physical_id = value
            elif key == "core id":
                core_id = value
            elif key == "cpu MHz":
                try:
                    mhz_values.append(float(value))
                except ValueError:
                    pass
            elif key == "cache size":
                match = re.match(r"(\d+)", value)
                if match and not info["cache_kb"]:
                    info["cache_kb"] = int(match.group(1))
            if physical_id and core_id:
                pairs.add((physical_id, core_id))
    except OSError:
        pass

    info["logical_cores"] = logical or os.cpu_count() or 0
    info["physical_cores"] = len(pairs) or info["logical_cores"]
    if mhz_values:
        info["mhz"] = round(sum(mhz_values) / len(mhz_values), 1)
    # 型号原样使用系统上报的字符串：不做翻译、改写或本地化，保留原始英文拼写、
    # 大小写与格式（含 "@ 3.00GHz" 等主频后缀）。仅当系统未上报任何型号时才回退。
    if not info["model"]:
        info["model"] = platform.processor() or platform.machine() or "未知处理器"
    return info


def read_cpu_times() -> list[list[int]]:
    """读取 /proc/stat 的 cpu 行，返回 [[idle, total], ...]，索引 0 为整机。

    解析细节（字段含义、遇到非 cpu 行即停止）见 ``parsers.parse_cpu_times``；
    本函数只负责读取文件，读取失败仍按原样抛 OSError 交由上层记录。
    """
    return parse_cpu_times(read_text(PROC_STAT))


def compute_cpu_usage(
    before: list[list[int]], after: list[list[int]]
) -> tuple[float, list[float]]:
    """由两次采样计算 (整机使用率, 各核心使用率)。"""

    def ratio(old: list[int], new: list[int]) -> float:
        delta_total = new[1] - old[1]
        if delta_total <= 0:
            return 0.0
        delta_idle = new[0] - old[0]
        return max(0.0, min(100.0, (1 - delta_idle / delta_total) * 100))

    if not before or not after:
        return 0.0, []
    total = ratio(before[0], after[0])
    # CPU 热插拔可能导致两次采样的核心数不同：按索引对齐，只计算共有部分；
    # 这不是致命错误（也无需记入 errors），避免 zip 静默截断带来的困惑。
    if len(before) != len(after):
        logger.debug(
            "CPU 核心数在采样间变化: %d -> %d，按索引对齐计算",
            len(before),
            len(after),
        )
    shared = min(len(before), len(after))
    per_core = [ratio(before[index], after[index]) for index in range(1, shared)]
    return total, per_core


def collect_load() -> dict[str, float]:
    load1, load5, load15 = os.getloadavg()
    return {"load1": load1, "load5": load5, "load15": load15}


# --------------------------------------------------------------------------- #
# 内存 / SWAP
# --------------------------------------------------------------------------- #
def collect_memory() -> dict[str, dict[str, Any]]:
    """读取 /proc/meminfo 并推导内存 / SWAP 指标；默认口径标记 ``source="proc"``。

    推导逻辑（available / cached / used / percent 等口径）见
    ``parsers.compute_memory``；``source`` 由本 I/O 层添加，容器内
    ``apply_cgroup_memory`` 会把它改写为 "cgroup"。
    """
    result = compute_memory(parse_meminfo(read_text(PROC_MEMINFO)))
    result["memory"]["source"] = "proc"
    return result


# --------------------------------------------------------------------------- #
# cgroup 限额（容器口径修正）
# --------------------------------------------------------------------------- #
def _read_cgroup_text(path: str) -> str | None:
    """读取单个 cgroup 文件；文件不存在或无权限时返回 None。

    宿主机上通常不存在 cgroup 限额文件，因此“读不到”属于正常情况，
    不记入 errors，也不抛出异常。
    """
    try:
        return read_text(path).strip()
    except OSError:
        return None


def _cgroup_int(raw: str | None) -> int | None:
    """解析 cgroup 文件中的整数；空值、"max" 或非法内容返回 None。"""
    if raw is None:
        return None
    value = raw.strip()
    if not value or value == "max":
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _parse_cgroup_memory_limit(raw: str | None) -> int | None:
    """解析内存上限；"max"、0、负数与 v1 无限制哨兵值都返回 None。"""
    value = _cgroup_int(raw)
    if value is None or value <= 0 or value >= CGROUP_UNLIMITED_BYTES:
        return None
    return value


def _parse_cgroup_cpu_quota(quota_raw: str | None, period_raw: str | None) -> float | None:
    """由 quota / period 计算可用核心数；"max" 或非法值返回 None。"""
    quota = _cgroup_int(quota_raw)
    period = _cgroup_int(period_raw)
    if not quota or not period or quota <= 0 or period <= 0:
        return None
    return round(quota / period, 2)


def read_cgroup_limits() -> dict[str, Any]:
    """读取当前进程所在 cgroup 的内存 / CPU 配额。

    返回 ``{"memory_limit", "memory_current", "cpu_cores"}``，任一字段读不到
    即为 None。优先使用 cgroup v2（``memory.max`` / ``memory.current`` /
    ``cpu.max``），v2 文件不存在时回退 cgroup v1。

    容器内 /proc 统计的是宿主机资源，直接展示会严重高估可用内存与核心数，
    因此采集快照时以本函数的限额为准。本函数不抛异常。
    """
    memory_limit: int | None = None
    memory_current: int | None = None
    cpu_cores: float | None = None

    # 内存：v2 的 memory.max 存在（即使是 "max"）就说明系统在用 v2，不再看 v1
    memory_max_raw = _read_cgroup_text(CGROUP_V2_MEMORY_MAX)
    if memory_max_raw is not None:
        memory_limit = _parse_cgroup_memory_limit(memory_max_raw)
        memory_current = _cgroup_int(_read_cgroup_text(CGROUP_V2_MEMORY_CURRENT))
    else:
        memory_limit_raw = _read_cgroup_text(CGROUP_V1_MEMORY_LIMIT)
        if memory_limit_raw is not None:
            memory_limit = _parse_cgroup_memory_limit(memory_limit_raw)
            memory_current = _cgroup_int(_read_cgroup_text(CGROUP_V1_MEMORY_USAGE))

    # CPU：v2 cpu.max 形如 "400000 100000" 或 "max 100000"
    cpu_max_raw = _read_cgroup_text(CGROUP_V2_CPU_MAX)
    if cpu_max_raw is not None:
        fields = cpu_max_raw.split()
        if len(fields) >= 2:
            cpu_cores = _parse_cgroup_cpu_quota(fields[0], fields[1])
    else:
        cpu_cores = _parse_cgroup_cpu_quota(
            _read_cgroup_text(CGROUP_V1_CPU_QUOTA),
            _read_cgroup_text(CGROUP_V1_CPU_PERIOD),
        )

    return {
        "memory_limit": memory_limit,
        "memory_current": memory_current,
        "cpu_cores": cpu_cores,
    }


def apply_cgroup_memory(
    memory: dict[str, Any], limits: dict[str, Any] | None = None
) -> dict[str, Any]:
    """用 cgroup 限额修正 /proc 口径的内存数据（返回新字典，不修改入参）。

    仅当限额有效且不超过宿主机物理内存（``memory["total"]``）时覆盖：
    total 换成限额，used 换成容器用量，available/percent 按容器口径重算。
    同时把 /proc 的 free/buffers/cached 清零——它们是宿主机全局口径，
    与容器限额混在一起会误导读者。

    未覆盖时保留 /proc 数值并标记 ``source="proc"``；覆盖时标记
    ``source="cgroup"``，便于上层区分数据来源。
    """
    result = dict(memory or {})
    limits = limits or {}
    try:
        host_total = int(result.get("total") or 0)
    except (TypeError, ValueError):
        host_total = 0

    try:
        limit = int(limits.get("memory_limit") or 0)
    except (TypeError, ValueError):
        limit = 0
    # 限额大于宿主机物理内存通常意味着未设限（或读到了宿主机的 cgroup），不覆盖
    if limit <= 0 or (host_total and limit > host_total):
        result["source"] = "proc"
        return result

    raw_current = limits.get("memory_current")
    current = -1
    if raw_current is not None:
        try:
            current = int(raw_current)
        except (TypeError, ValueError):
            current = -1
    if current < 0:
        # 读不到容器用量时退回 /proc 已用量，并截断到限额以内
        current = max(int(result.get("used") or 0), 0)
    current = min(current, limit)

    result["total"] = limit
    result["used"] = current
    result["available"] = max(limit - current, 0)
    result["percent"] = current / limit * 100 if limit else 0.0
    result["free"] = 0
    result["buffers"] = 0
    result["cached"] = 0
    result["source"] = "cgroup"
    return result


# --------------------------------------------------------------------------- #
# 磁盘分区 / 磁盘 IO
# --------------------------------------------------------------------------- #
def statvfs_usage(path: str) -> tuple[float, int, int, int]:
    """返回 (使用率, 总容量, 已用, 可用)。"""
    stat = os.statvfs(path)
    total = stat.f_blocks * stat.f_frsize
    used = (stat.f_blocks - stat.f_bfree) * stat.f_frsize
    avail = stat.f_bavail * stat.f_frsize
    percent = used / total * 100 if total else 0.0
    return percent, total, used, avail


def collect_partitions(disk_path: str = "/") -> list[dict[str, Any]]:
    """真实磁盘分区列表（过滤伪文件系统与 docker/snap 内部挂载）。

    网络 / 分布式文件系统（``NETWORK_FS`` 与 ``fuse.*``）的 statvfs 可能
    永久阻塞（D 状态），因此只按 /proc/mounts 信息上报，容量字段填 0。
    """
    partitions: list[dict[str, Any]] = []
    seen: set[str] = set()
    mount_devs: dict[str, int] = {}
    try:
        mounts = read_text(PROC_MOUNTS).splitlines()
    except OSError:
        mounts = []

    for line in mounts:
        fields = line.split()
        if len(fields) < 3:
            continue
        device = sanitize_field(decode_mount_field(fields[0]))
        mountpoint = sanitize_field(decode_mount_field(fields[1]))
        fstype = fields[2]
        if fstype in EXCLUDED_FS:
            continue
        network_fs = fstype in NETWORK_FS or fstype.startswith(NETWORK_FS_PREFIX)
        if not network_fs and (
            not device.startswith("/dev/") or EXCLUDED_DEVICE_RE.match(device)
        ):
            continue
        if mountpoint.startswith(EXCLUDED_MOUNT_PREFIXES):
            continue
        if device in seen:
            continue
        seen.add(device)
        if network_fs:
            # 网络挂载不调用 statvfs（可能 D 状态死锁），只保留 /proc/mounts 信息
            partitions.append(
                {
                    "device": device,
                    "mountpoint": mountpoint,
                    "fstype": fstype,
                    "percent": 0.0,
                    "total": 0,
                    "used": 0,
                    "avail": 0,
                }
            )
            continue
        try:
            percent, total, used, avail = statvfs_usage(mountpoint)
        except OSError:
            continue
        try:
            mount_devs[mountpoint] = os.stat(mountpoint).st_dev
        except OSError:
            pass
        partitions.append(
            {
                "device": device,
                "mountpoint": mountpoint,
                "fstype": fstype,
                "percent": percent,
                "total": total,
                "used": used,
                "avail": avail,
            }
        )

    partitions.sort(key=lambda item: item["mountpoint"] != "/")
    # 配置的统计路径若不在列表中（例如自定义目录），单独补一项；
    # 但若它与已有分区同属一个文件系统（st_dev 相同，如 /var 与根分区），
    # 视为同一分区不再追加，避免 /var 与 / 的容量重复累加。
    if disk_path and not any(item["mountpoint"] == disk_path for item in partitions):
        path_dev: int | None = None
        try:
            path_dev = os.stat(disk_path).st_dev
        except OSError:
            pass
        if path_dev is None or not any(dev == path_dev for dev in mount_devs.values()):
            try:
                percent, total, used, avail = statvfs_usage(disk_path)
                partitions.append(
                    {
                        "device": sanitize_field(disk_path),
                        "mountpoint": sanitize_field(disk_path),
                        "fstype": "",
                        "percent": percent,
                        "total": total,
                        "used": used,
                        "avail": avail,
                    }
                )
            except OSError:
                pass
    return partitions


def read_disk_io() -> tuple[int, int]:
    """整盘累计读写字节数（不含分区条目，避免重复计数）。

    解析细节（整盘匹配、扇区换算、dm-/md/rbd 回退）见
    ``parsers.parse_diskstats``；本函数只负责读取 /proc/diskstats。
    """
    return parse_diskstats(read_text(PROC_DISKSTATS))


# --------------------------------------------------------------------------- #
# 网络
# --------------------------------------------------------------------------- #
def is_virtual_interface(name: str) -> bool:
    """网卡名是否属于容器 / 虚拟化产生的虚拟网卡（含回环）。"""
    return name.startswith(VIRTUAL_IFACE_PREFIXES)


def read_net_iface_counters(
    interface: str = "", include_virtual: bool = False
) -> dict[str, tuple[int, int]]:
    """每块网卡的 (发送, 接收) 累计字节，过滤口径与 ``read_net_counters`` 一致。

    解析 / 过滤细节见 ``parsers.parse_net_dev``：显式配置 interface 时
    不受虚拟网卡过滤影响（lo 也可采集），未配置时始终排除 lo。
    读取 /proc/net/dev 失败时返回空字典。
    """
    try:
        return parse_net_dev(read_text(PROC_NET_DEV), interface, include_virtual)
    except OSError:
        return {}


def read_net_counters(
    interface: str = "", include_virtual: bool = False
) -> tuple[int, int]:
    """累计 (发送字节, 接收字节)。

    interface 为空时汇总网卡；默认排除 lo 与 docker/veth 等虚拟网卡，
    include_virtual=True 时连虚拟网卡一起汇总。
    """
    sent = received = 0
    for iface_sent, iface_recv in read_net_iface_counters(
        interface, include_virtual
    ).values():
        sent += iface_sent
        received += iface_recv
    return sent, received


def _ipv4_of(ifname: str) -> str:
    """通过 ioctl 读取网卡 IPv4 地址（无 ip 命令依赖）。"""
    if fcntl is None:
        return ""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        packed = struct.pack("256s", ifname[:15].encode("utf-8"))
        result = socket.inet_ntoa(fcntl.ioctl(sock.fileno(), 0x8915, packed)[20:24])
        return result
    except OSError:
        return ""
    finally:
        sock.close()


def collect_net_interfaces(
    interface: str = "", include_virtual: bool = False
) -> list[dict[str, Any]]:
    """网卡列表：名称、IPv4、MAC、累计流量、是否启用。

    未显式指定 interface 时默认排除 lo 与 docker/veth 等虚拟网卡，
    include_virtual=True 时一并列出（与 ``read_net_counters`` 口径一致）。

    注：采集热路径目前不再调用本函数（network.interfaces 未被任何渲染器
    展示），保留供调试与后续接入。
    """
    items: list[dict[str, Any]] = []
    # 先从 /proc/net/dev 取累计流量
    counters: dict[str, tuple[int, int]] = {}
    try:
        for line in read_text(PROC_NET_DEV).splitlines()[2:]:
            name, _, rest = line.partition(":")
            name = name.strip()
            if not name:
                continue
            fields = rest.split()
            try:
                counters[name] = (int(fields[0]), int(fields[8]))
            except (IndexError, ValueError):
                continue
    except OSError:
        pass

    for name, (received, sent) in counters.items():
        if interface:
            # 显式指定网卡时不跳过 lo（network_interface="lo" 应当可用）
            if name != interface:
                continue
        else:
            # 未显式指定时才跳过回环网卡
            if name == "lo":
                continue
            if not include_virtual and is_virtual_interface(name):
                continue
        state = ""
        mac = ""
        try:
            state = read_text(os.path.join(SYS_NET, name, "operstate")).strip()
        except OSError:
            pass
        try:
            mac = read_text(os.path.join(SYS_NET, name, "address")).strip()
        except OSError:
            pass
        items.append(
            {
                "name": name,
                "ipv4": _ipv4_of(name),
                "mac": mac,
                "rx": received,
                "tx": sent,
                "state": state,
                "up": state.lower() in ("up", "unknown", ""),
            }
        )
    items.sort(key=lambda item: (not item["up"], item["name"]))
    return items


def collect_connections() -> dict[str, int]:
    """网络连接数统计：总数、已建立、监听、TIME_WAIT。

    逐个读取 /proc/net/{tcp,tcp6,udp,udp6}：每个文件的数据行数计入对应
    协议，``total`` 为四个协议之和；状态位（01/0A/06）只对 tcp / tcp6
    统计。协议文件的解析见 ``parsers.parse_connection_text``。
    """
    counts = {
        "tcp": 0,
        "tcp6": 0,
        "udp": 0,
        "udp6": 0,
        "established": 0,
        "listen": 0,
        "time_wait": 0,
        "total": 0,
    }
    for name in ("tcp", "tcp6", "udp", "udp6"):
        try:
            rows, states = parse_connection_text(read_text(f"/proc/net/{name}"))
        except OSError:
            continue
        counts[name] = rows
        if not name.startswith("tcp"):
            continue
        counts["established"] += states["established"]
        counts["listen"] += states["listen"]
        counts["time_wait"] += states["time_wait"]
    counts["total"] = counts["tcp"] + counts["tcp6"] + counts["udp"] + counts["udp6"]
    return counts


# --------------------------------------------------------------------------- #
# 进程
# --------------------------------------------------------------------------- #
def read_process_table() -> dict[int, dict[str, Any]]:
    """读取全部进程的 CPU 累计时间、RSS、线程数。"""
    table: dict[int, dict[str, Any]] = {}
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            raw = read_text(f"/proc/{pid}/stat")
        except OSError:
            continue
        right = raw.rfind(")")
        left = raw.find("(")
        if left < 0 or right < 0:
            continue
        name = sanitize_process_name(raw[left + 1 : right])
        fields = raw[right + 2 :].split()
        if len(fields) < 22:
            continue
        try:
            utime = int(fields[11])
            stime = int(fields[12])
            threads = int(fields[17])
            rss = int(fields[21])
            uid = os.stat(f"/proc/{pid}").st_uid
        except (ValueError, OSError):
            continue
        table[pid] = {
            "name": name,
            "ticks": utime + stime,
            "rss": rss * PAGE_SIZE,
            "threads": threads,
            "uid": uid,
        }
    return table


def count_processes() -> int:
    """只统计可见进程数量，不读取每个进程的 stat 文件。"""
    try:
        with os.scandir("/proc") as entries:
            return sum(1 for entry in entries if entry.name.isdigit())
    except OSError:
        return 0


def process_summary(table: dict[int, dict[str, Any]]) -> dict[str, int]:
    return {
        "processes": len(table),
        "threads": sum(item.get("threads", 0) for item in table.values()),
    }


_user_cache: dict[int, str] = {}


def _user_name(uid: int) -> str:
    # 非 Unix / 无 pwd 模块的环境（如开发机 Windows）无法解析用户名，
    # 直接退回数字 UID；不写缓存，避免之后 pwd 可用时缓存被污染
    if pwd is None:
        return str(uid)
    if uid not in _user_cache:
        try:
            _user_cache[uid] = pwd.getpwuid(uid).pw_name
        except KeyError:
            _user_cache[uid] = str(uid)
    return _user_cache[uid]


def top_processes(
    before: dict[int, dict[str, Any]],
    after: dict[int, dict[str, Any]],
    interval: float,
    limit: int = 5,
    sort_key: str = "cpu",
    mem_total: int = 0,
) -> list[dict[str, Any]]:
    """按 CPU 或内存排序的进程排行（CPU 由两次采样差值计算）。"""
    items: list[dict[str, Any]] = []
    for pid, info in after.items():
        previous = before.get(pid)
        cpu_percent = 0.0
        if previous and interval > 0:
            delta = info["ticks"] - previous["ticks"]
            if delta > 0:
                cpu_percent = delta / CLK_TCK / interval * 100
        items.append(
            {
                "pid": pid,
                "name": info["name"],
                "user": _user_name(info.get("uid", 0)),
                "cpu_percent": round(max(cpu_percent, 0.0), 1),
                "memory": info["rss"],
                "memory_percent": round(info["rss"] / mem_total * 100, 1) if mem_total else 0.0,
                "threads": info["threads"],
            }
        )
    if sort_key == "memory":
        items.sort(key=lambda item: item["memory"], reverse=True)
    else:
        items.sort(key=lambda item: (item["cpu_percent"], item["memory"]), reverse=True)
    return items[: max(1, limit)]


# --------------------------------------------------------------------------- #
# 运行时长 / 深度指标（温度、GPU、容器、电池）
# --------------------------------------------------------------------------- #
def collect_uptime() -> tuple[float, float]:
    """返回 (运行秒数, 开机时间戳)。"""
    uptime = float(read_text(PROC_UPTIME).split()[0])
    return uptime, time.time() - uptime


def collect_temperature() -> dict[str, Any] | None:
    """温度传感器（thermal zone），无传感器时返回 None。"""
    base = SYS_THERMAL
    samples: list[dict[str, Any]] = []
    if os.path.isdir(base):
        for entry in sorted(os.listdir(base)):
            if not entry.startswith("thermal_zone"):
                continue
            raw = read_int(os.path.join(base, entry, "temp"))
            if raw is None:
                continue
            label = ""
            try:
                label = read_text(os.path.join(base, entry, "type")).strip()
            except OSError:
                pass
            samples.append({"label": label or entry, "celsius": round(raw / 1000.0, 1)})
    if not samples:
        return None
    hottest = max(samples, key=lambda item: item["celsius"])
    average = sum(item["celsius"] for item in samples) / len(samples)
    return {
        "count": len(samples),
        "hottest": hottest,
        "average": round(average, 1),
        "samples": samples[:6],
    }


def collect_gpu(errors: _Errors | None = None) -> list[dict[str, Any]] | None:
    """NVIDIA GPU（需要 nvidia-smi）。"""
    output = run_command(
        [
            "nvidia-smi",
            "--query-gpu=name,utilization.gpu,temperature.gpu,memory.used,memory.total",
            "--format=csv,noheader,nounits",
        ],
        timeout=3.0,
        errors=errors,
        label="nvidia-smi",
    )
    if not output:
        return None
    gpus: list[dict[str, Any]] = []
    for line in output.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 5:
            continue
        try:
            gpus.append(
                {
                    "name": parts[0] or "NVIDIA GPU",
                    "utilization": float(parts[1]),
                    "temperature": float(parts[2]),
                    "memory_used": float(parts[3]) * 1024 * 1024,
                    "memory_total": float(parts[4]) * 1024 * 1024,
                }
            )
        except ValueError:
            continue
    return gpus or None


def collect_containers(
    timeout: float = 4.0, errors: _Errors | None = None
) -> dict[str, Any] | None:
    """Docker 容器概览（需要 docker CLI 与访问权限）。"""
    output = run_command(
        ["docker", "ps", "-a", "--format", "{{.Names}}\t{{.State}}\t{{.Image}}"],
        timeout=timeout,
        errors=errors,
        label="docker",
    )
    if output is None:
        return None
    items: list[dict[str, Any]] = []
    for line in output.splitlines():
        parts = line.split("\t")
        if not parts or not parts[0].strip():
            continue
        items.append(
            {
                "name": parts[0].strip(),
                "state": (parts[1].strip() if len(parts) > 1 else ""),
                "image": (parts[2].strip() if len(parts) > 2 else ""),
            }
        )
    running = sum(1 for item in items if item["state"].lower() == "running")
    return {
        "total": len(items),
        "running": running,
        "stopped": len(items) - running,
        "items": items[:20],
    }


def collect_battery() -> dict[str, Any] | None:
    """电池状态（笔记本 / 部分云主机），无电池返回 None。"""
    base = SYS_POWER_SUPPLY
    if not os.path.isdir(base):
        return None
    for entry in sorted(os.listdir(base)):
        if not entry.upper().startswith("BAT"):
            continue
        capacity = read_int(os.path.join(base, entry, "capacity"))
        if capacity is None:
            continue
        status = ""
        try:
            status = read_text(os.path.join(base, entry, "status")).strip()
        except OSError:
            pass
        return {
            "name": entry,
            "percent": max(0, min(100, capacity)),
            "status": status,
            "plugged": status.lower() in ("charging", "full"),
        }
    return None


# --------------------------------------------------------------------------- #
# 采样与快照组装
# --------------------------------------------------------------------------- #
def _probe_dynamic(
    interface: str,
    include_virtual: bool = False,
    include_processes: bool = True,
) -> dict[str, Any]:
    """一次动态采样，并为每个指标记录真实采样时间。"""
    errors = _Errors()
    cpu_times = errors.call("CPU 采样", read_cpu_times, [])
    net = errors.call(
        "网络采样", read_net_counters, (0, 0), interface, include_virtual=include_virtual
    )
    disk_io = errors.call("磁盘 IO 采样", read_disk_io, (0, 0))
    # 按网卡的累计值用于跨样本对齐计算速率（网卡增减时避免总量跳变）
    net_ifaces = errors.call(
        "网络采样(按网卡)",
        read_net_iface_counters,
        {},
        interface,
        include_virtual=include_virtual,
    )
    sampled_at = time.monotonic()

    processes: dict[int, dict[str, Any]] = {}
    process_sampled_at = sampled_at
    if include_processes:
        processes = errors.call("进程采样", read_process_table, {})
        process_sampled_at = time.monotonic()

    return {
        "cpu_times": cpu_times,
        "net": net,
        "net_ifaces": net_ifaces,
        "disk_io": disk_io,
        "processes": processes,
        "sampled_at": sampled_at,
        "process_sampled_at": process_sampled_at,
        "errors": errors.items,
    }


# 不变量静态信息的进程级缓存：os-release / DMI / cpuinfo 等每次快照重读
# 浪费较大，且在进程生命周期内不会变化，按 TTL 复用（monotonic 时间戳）。
STATIC_CACHE_TTL = 30.0
CONNECTIONS_CACHE_TTL = 5.0
_static_cache: dict[str, tuple[float, Any]] = {}


def _cached_static(
    key: str, factory: Callable[[], Any], ttl: float = STATIC_CACHE_TTL
) -> Any:
    """按 key 缓存 ``factory`` 的结果；字典返回浅拷贝，避免调用方污染缓存。"""
    now = time.monotonic()
    hit = _static_cache.get(key)
    if hit is not None and now - hit[0] < ttl:
        value = hit[1]
    else:
        value = factory()
        _static_cache[key] = (now, value)
    return dict(value) if isinstance(value, dict) else value


# 扩展指标需要执行 nvidia-smi / docker，单次开销可达数百毫秒，而详情报告
# 可能被频繁触发；给它们一个进程级短缓存，避免每个请求都拉起子进程。
EXTENDED_CACHE_TTL = 30.0
_extended_cache: dict[str, tuple[float, Any]] = {}


def _cached_extended(
    name: str, func: Callable[[], Any], ttl: float | None = None
) -> Any:
    """按 ``name`` 缓存外部命令结果，TTL 内直接复用。

    ``func`` 抛异常时返回 None 且不写入缓存（下次请求会重试）；
    缓存的是真值（包括合法的 None，例如未安装 docker），避免反复探测。
    """
    if ttl is None:
        # 运行时读取模块常量，便于测试或上层调整 TTL
        ttl = EXTENDED_CACHE_TTL
    now = time.monotonic()
    hit = _extended_cache.get(name)
    if hit is not None and now - hit[0] < ttl:
        return hit[1]
    try:
        result = func()
    except Exception as exc:  # noqa: BLE001 - 外部命令失败不应中断快照
        logger.debug("扩展指标采集失败 [%s]: %s", name, exc)
        return None
    _extended_cache[name] = (now, result)
    return result


def _collect_static(
    errors: _Errors,
    *,
    deep: bool,
    extended_metrics: bool,
    disk_path: str,
) -> dict[str, Any]:
    """所有与双次采样无关的采集，统一在单个工作线程内完成。

    不变量项（系统信息 / DMI / CPU 型号 / 数据范围）走进程级 TTL 缓存；
    /proc/mounts 的 statvfs 保持每份快照重新读取，网络连接给 5s 短缓存。
    """
    static: dict[str, Any] = {}
    static["host"] = errors.call("系统信息", _cached_static, {}, "host", collect_host)
    static["scope"] = errors.call(
        "数据范围",
        _cached_static,
        {"mode": "unknown", "label": "未知"},
        "scope",
        lambda: collect_scope(static["host"]),
    )
    static["cpu_static"] = errors.call(
        "CPU 型号", _cached_static, {}, "cpu_static", collect_cpu_static
    )
    # cgroup 限额读取很便宜，但决定内存 / CPU 是否改用容器口径，必须每次都读
    static["cgroup"] = errors.call(
        "cgroup 限额",
        read_cgroup_limits,
        {"memory_limit": None, "memory_current": None, "cpu_cores": None},
    )
    static["memory"] = errors.call("内存", collect_memory, {"memory": {}, "swap": {}})
    static["load"] = errors.call("负载", collect_load, {"load1": 0.0, "load5": 0.0, "load15": 0.0})
    static["uptime"] = errors.call("运行时长", collect_uptime, (0.0, 0.0))
    static["partitions"] = errors.call("磁盘分区", collect_partitions, [], disk_path)
    static["connections"] = errors.call(
        "网络连接",
        _cached_static,
        {},
        "connections",
        collect_connections,
        CONNECTIONS_CACHE_TTL,
    )
    # 注：network.interfaces 未被任何渲染器展示，采集热路径不再收集网卡列表
    # （collect_net_interfaces 仍保留，供调试与后续接入）。
    collect_extended = deep and extended_metrics
    if collect_extended:
        # 温度 / 电池只是读 /sys 下的小文件，保持每次实时采集；
        # GPU / 容器要执行子进程，走 30s 缓存避免频繁触发 nvidia-smi、docker
        static["temperature"] = errors.call("温度", collect_temperature, None)
        static["gpu"] = errors.call(
            "GPU",
            _cached_extended,
            None,
            "gpu",
            lambda: collect_gpu(errors=errors),
        )
        static["containers"] = errors.call(
            "容器",
            _cached_extended,
            None,
            "containers",
            lambda: collect_containers(errors=errors),
        )
        static["battery"] = errors.call("电池", collect_battery, None)
    else:
        static["temperature"] = None
        static["gpu"] = None
        static["containers"] = None
        static["battery"] = None
    return static


async def collect_snapshot(
    *,
    interval: float = 0.5,
    disk_path: str = "/",
    interface: str = "",
    top_n: int = 5,
    process_sort_key: str = "cpu",
    include_processes: bool | None = None,
    process_mode: str = "details",
    include_deep: bool = True,
    extended_metrics: bool = False,
    include_virtual_interfaces: bool = False,
) -> dict[str, Any]:
    """采集一份完整的主机状态快照（JSON 友好结构）。

    ``process_mode`` 支持 ``none``、``count``、``details``。紧凑报告只取进程数，
    避免为一次采样完整读取两次 /proc；``include_processes`` 仅保留给旧调用方。
    """
    if include_processes is not None:
        process_mode = "details" if include_processes else "none"
    if process_mode not in ("none", "count", "details"):
        raise ValueError(f"未知进程采集模式: {process_mode}")

    interval = min(max(float(interval), 0.1), 5.0)
    errors = _Errors()
    include_process_details = process_mode == "details"

    static_task = asyncio.create_task(
        asyncio.to_thread(
            _collect_static,
            errors,
            deep=include_deep,
            extended_metrics=extended_metrics,
            disk_path=disk_path,
        )
    )

    try:
        before = await asyncio.to_thread(
            _probe_dynamic, interface, include_virtual_interfaces, include_process_details
        )
        await asyncio.sleep(interval)
        after = await asyncio.to_thread(
            _probe_dynamic, interface, include_virtual_interfaces, include_process_details
        )
        static = await static_task
    finally:
        # 探针阶段抛异常时也要等待或取消 static_task，避免孤儿任务与
        # "exception never retrieved" 告警。
        if not static_task.done():
            static_task.cancel()
        try:
            await static_task
        except (asyncio.CancelledError, Exception):
            pass

    for item in [*before.get("errors", []), *after.get("errors", [])]:
        if item not in errors.items:
            errors.items.append(item)

    elapsed = max(after["sampled_at"] - before["sampled_at"], 1e-6)
    process_elapsed = max(
        after["process_sampled_at"] - before["process_sampled_at"], 1e-6
    )

    cpu_usage, per_core = compute_cpu_usage(before["cpu_times"], after["cpu_times"])
    cpu_static = static.get("cpu_static") or {}
    cores = cpu_static.get("logical_cores") or os.cpu_count() or 1
    cgroup_limits = static.get("cgroup") or {}

    cpu_snapshot = {
        "model": cpu_static.get("model", ""),
        "logical_cores": cpu_static.get("logical_cores", cores),
        "physical_cores": cpu_static.get("physical_cores", cores),
        "mhz": cpu_static.get("mhz", 0.0),
        "cache_kb": cpu_static.get("cache_kb", 0),
        "usage": round(cpu_usage, 1),
        "per_core": [round(item, 1) for item in per_core],
    }
    quota_cores = cgroup_limits.get("cpu_cores")
    if quota_cores:
        # 只补充配额字段，不改动 logical_cores（它仍表示宿主机逻辑核心数），
        # 由消费方自行决定展示「配额 2 核 / 宿主机 8 核」这类信息
        cpu_snapshot["quota_cores"] = quota_cores

    load = static.get("load") or {"load1": 0.0, "load5": 0.0, "load15": 0.0}
    load["percent"] = load["load1"] / cores * 100 if cores else 0.0

    memory = static.get("memory") or {}
    host_memory = memory.get("memory") or {}
    # /proc 口径在容器内是宿主机数据，若有 cgroup 限额则改写成容器口径
    memory_section = (
        apply_cgroup_memory(host_memory, cgroup_limits) if host_memory else {}
    )
    mem_total = memory_section.get("total", 0)

    net_sent, net_recv = after["net"]
    prev_sent, prev_recv = before["net"]
    # 优先按网卡逐块求差再求和，只统计两次采样都存在的网卡，
    # 避免 include_virtual 口径变化或网卡增减造成速率跳变。
    before_ifaces = before.get("net_ifaces") or {}
    after_ifaces = after.get("net_ifaces") or {}
    common = [name for name in after_ifaces if name in before_ifaces]
    if before_ifaces and after_ifaces and common:
        upload_delta = 0
        download_delta = 0
        for name in common:
            sent_delta = after_ifaces[name][0] - before_ifaces[name][0]
            recv_delta = after_ifaces[name][1] - before_ifaces[name][1]
            if sent_delta < 0 or recv_delta < 0:
                errors.items.append(f"网络计数器回退（网卡 {name} 重置），速率按 0 计")
            upload_delta += max(sent_delta, 0)
            download_delta += max(recv_delta, 0)
    else:
        if net_sent < prev_sent or net_recv < prev_recv:
            errors.items.append("网络计数器回退（接口重置），速率按 0 计")
        upload_delta = max(net_sent - prev_sent, 0)
        download_delta = max(net_recv - prev_recv, 0)
    upload_rate = upload_delta / elapsed
    download_rate = download_delta / elapsed

    disk_read, disk_write = after["disk_io"]
    prev_read, prev_write = before["disk_io"]
    if disk_read < prev_read or disk_write < prev_write:
        errors.items.append("磁盘 IO 计数器回退（设备重置），速率按 0 计")
    disk_read_rate = max(disk_read - prev_read, 0) / elapsed
    disk_write_rate = max(disk_write - prev_write, 0) / elapsed

    process_info: dict[str, Any] = {}
    if process_mode == "count":
        # /proc 扫描放到工作线程，避免阻塞事件循环
        process_count = await asyncio.to_thread(count_processes)
        process_info = {"processes": process_count, "threads": 0, "top": []}
    elif process_mode == "details":
        process_info = process_summary(after["processes"])
        # pwd.getpwuid 可能在 NSS/LDAP 上阻塞，整个进程排行计算放进工作线程
        process_info["top"] = await asyncio.to_thread(
            top_processes,
            before["processes"],
            after["processes"],
            process_elapsed,
            limit=top_n,
            sort_key=process_sort_key,
            mem_total=mem_total,
        )

    uptime, boot_time = static["uptime"]

    snapshot: dict[str, Any] = {
        "collected_at": time.time(),
        "interval": elapsed,
        "scope": static.get("scope") or {"mode": "unknown", "label": "未知"},
        "host": static.get("host") or {},
        "cpu": cpu_snapshot,
        "load": load,
        "memory": memory_section,
        "swap": memory.get("swap", {}),
        "partitions": static["partitions"],
        "disk_io": {
            "total_read": disk_read,
            "total_write": disk_write,
            "read_rate": disk_read_rate,
            "write_rate": disk_write_rate,
        },
        "network": {
            "sent": net_sent,
            "received": net_recv,
            "upload_rate": upload_rate,
            "download_rate": download_rate,
        },
        "connections": static["connections"],
        "processes": process_info,
        "uptime": uptime,
        "boot_time": boot_time,
        "temperature": static.get("temperature"),
        "gpu": static.get("gpu"),
        "containers": static.get("containers"),
        "battery": static.get("battery"),
        "errors": errors.items,
    }
    return snapshot
