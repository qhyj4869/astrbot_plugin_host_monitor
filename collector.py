"""主机指标采集层。

只依赖 Python 标准库与 Linux 的 /proc、/sys 接口，不引入第三方包，因此：
* 可以在 AstrBot 进程内安全调用（所有采集都放进线程，不阻塞事件循环）；
* 可以脱离 AstrBot 单独导入测试。

单项指标采集失败时只记录到 ``errors``，不影响其它指标。
"""

from __future__ import annotations

import asyncio
import logging
import os
import platform
import pwd
import re
import shutil
import socket
import struct
import subprocess
import time
from typing import Any, Callable

logger = logging.getLogger("astrbot")

BYTE_UNITS = ("B", "KiB", "MiB", "GiB", "TiB", "PiB")

CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
PAGE_SIZE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
SECTOR_SIZE = 512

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

# 伪文件系统 / 与主机容量无关的挂载，不参与磁盘统计
EXCLUDED_FS = {
    "sysfs", "proc", "devtmpfs", "devpts", "tmpfs", "cgroup", "cgroup2", "pstore",
    "bpf", "autofs", "hugetlbfs", "mqueue", "debugfs", "tracefs", "fusectl",
    "configfs", "binfmt_misc", "securityfs", "squashfs", "ramfs", "nsfs",
    "efivarfs", "overlay", "fuse.gvfsd-fuse", "fuse.portal", "rpc_pipefs",
    "nfsd", "selinuxfs",
}
# 这些挂载点属于 snap / docker 内部，不是用户可管理的分区
EXCLUDED_MOUNT_PREFIXES = ("/snap", "/var/lib/docker/rootfs", "/var/lib/kubelet")
# loop / 光驱 / 内存盘设备
EXCLUDED_DEVICE_RE = re.compile(r"^/dev/(loop|ram|sr|fd|zram|nbd)")
# 容器 / 虚拟化产生的网卡，默认不计入「服务器流量」，避免 docker、veth 干扰
VIRTUAL_IFACE_PREFIXES = ("veth", "docker", "br-", "virbr", "tun", "tap", "vmnet", "lo")
# 整盘设备名（含分区时会被排除），用于磁盘 IO 统计
WHOLE_DISK_RE = re.compile(r"^(sd[a-z]+|vd[a-z]+|xvd[a-z]+|hd[a-z]+|nvme\d+n\d+|mmcblk\d+)$")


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


def format_percent(value: float) -> str:
    return f"{value:.0f}%"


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


def run_command(command: list[str], timeout: float = 3.0) -> str | None:
    """执行外部命令；命令不存在 / 超时 / 非零退出时返回 None。"""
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
        return None
    if completed.returncode != 0:
        logger.debug(
            "外部命令返回非零 %r: %s", command, (completed.stderr or "").strip()[:200]
        )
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
    """读取 /proc/stat 的 cpu 行，返回 [[idle, total], ...]，索引 0 为整机。"""
    result: list[list[int]] = []
    for line in read_text(PROC_STAT).splitlines():
        if not line.startswith("cpu"):
            break
        parts = line.split()
        if len(parts) < 5:
            continue
        values = [int(item) for item in parts[1:]]
        idle = values[3] + (values[4] if len(values) > 4 else 0)  # idle + iowait
        result.append([idle, sum(values)])
    return result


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
    per_core = [ratio(old, new) for old, new in zip(before[1:], after[1:])]
    return total, per_core


def collect_load() -> dict[str, float]:
    load1, load5, load15 = os.getloadavg()
    return {"load1": load1, "load5": load5, "load15": load15}


# --------------------------------------------------------------------------- #
# 内存 / SWAP
# --------------------------------------------------------------------------- #
def collect_memory() -> dict[str, dict[str, Any]]:
    info: dict[str, int] = {}
    for line in read_text(PROC_MEMINFO).splitlines():
        key, _, rest = line.partition(":")
        fields = rest.split()
        if fields:
            try:
                info[key] = int(fields[0]) * 1024
            except ValueError:
                continue

    total = info.get("MemTotal", 0)
    available = info.get("MemAvailable")
    if available is None:
        available = info.get("MemFree", 0) + info.get("Buffers", 0) + info.get("Cached", 0)
    cached = max(
        info.get("Cached", 0) + info.get("SReclaimable", 0) - info.get("Shmem", 0), 0
    )
    buffers = info.get("Buffers", 0)
    used = max(total - available, 0)

    swap_total = info.get("SwapTotal", 0)
    swap_free = info.get("SwapFree", 0)
    swap_used = max(swap_total - swap_free, 0)

    return {
        "memory": {
            "total": total,
            "used": used,
            "available": available,
            "free": info.get("MemFree", 0),
            "buffers": buffers,
            "cached": cached,
            "percent": used / total * 100 if total else 0.0,
        },
        "swap": {
            "total": swap_total,
            "used": swap_used,
            "free": swap_free,
            "percent": swap_used / swap_total * 100 if swap_total else 0.0,
        },
    }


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
    """真实磁盘分区列表（过滤伪文件系统与 docker/snap 内部挂载）。"""
    partitions: list[dict[str, Any]] = []
    seen: set[str] = set()
    try:
        mounts = read_text(PROC_MOUNTS).splitlines()
    except OSError:
        mounts = []

    for line in mounts:
        fields = line.split()
        if len(fields) < 3:
            continue
        device = fields[0].replace("\\040", " ")
        mountpoint = fields[1].replace("\\040", " ")
        fstype = fields[2]
        if fstype in EXCLUDED_FS:
            continue
        if not device.startswith("/dev/") or EXCLUDED_DEVICE_RE.match(device):
            continue
        if mountpoint.startswith(EXCLUDED_MOUNT_PREFIXES):
            continue
        if device in seen:
            continue
        seen.add(device)
        try:
            percent, total, used, avail = statvfs_usage(mountpoint)
        except OSError:
            continue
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
    # 配置的统计路径若不在列表中（例如自定义目录），单独补一项
    if disk_path and not any(item["mountpoint"] == disk_path for item in partitions):
        try:
            percent, total, used, avail = statvfs_usage(disk_path)
            partitions.append(
                {
                    "device": disk_path,
                    "mountpoint": disk_path,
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
    """整盘累计读写字节数（不含分区条目，避免重复计数）。"""
    read_bytes = write_bytes = 0
    for line in read_text(PROC_DISKSTATS).splitlines():
        fields = line.split()
        if len(fields) < 10:
            continue
        name = fields[2]
        if not WHOLE_DISK_RE.match(name):
            continue
        try:
            read_bytes += int(fields[5]) * SECTOR_SIZE
            write_bytes += int(fields[9]) * SECTOR_SIZE
        except ValueError:
            continue
    return read_bytes, write_bytes


# --------------------------------------------------------------------------- #
# 网络
# --------------------------------------------------------------------------- #
def is_virtual_interface(name: str) -> bool:
    """网卡名是否属于容器 / 虚拟化产生的虚拟网卡（含回环）。"""
    return name.startswith(VIRTUAL_IFACE_PREFIXES)


def read_net_counters(
    interface: str = "", include_virtual: bool = False
) -> tuple[int, int]:
    """累计 (发送字节, 接收字节)。

    interface 为空时汇总网卡；默认排除 lo 与 docker/veth 等虚拟网卡，
    include_virtual=True 时连虚拟网卡一起汇总。
    """
    sent = received = 0
    for line in read_text(PROC_NET_DEV).splitlines()[2:]:
        name, _, rest = line.partition(":")
        name = name.strip()
        if not name or name == "lo":
            continue
        if interface:
            if name != interface:
                continue
        elif not include_virtual and is_virtual_interface(name):
            continue
        fields = rest.split()
        try:
            received += int(fields[0])
            sent += int(fields[8])
        except (IndexError, ValueError):
            continue
    return sent, received


def _ipv4_of(ifname: str) -> str:
    """通过 ioctl 读取网卡 IPv4 地址（无 ip 命令依赖）。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        packed = struct.pack("256s", ifname[:15].encode("utf-8"))
        result = socket.inet_ntoa(__import__("fcntl").ioctl(sock.fileno(), 0x8915, packed)[20:24])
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
        if name == "lo":
            continue
        if interface:
            if name != interface:
                continue
        elif not include_virtual and is_virtual_interface(name):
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
    """网络连接数统计：总数、已建立、监听、TIME_WAIT。"""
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
            lines = read_text(f"/proc/net/{name}").splitlines()[1:]
        except OSError:
            continue
        counts[name] = len(lines)
        if not name.startswith("tcp"):
            continue
        for line in lines:
            fields = line.split()
            if len(fields) < 4:
                continue
            state = fields[3]
            if state == "01":
                counts["established"] += 1
            elif state == "0A":
                counts["listen"] += 1
            elif state == "06":
                counts["time_wait"] += 1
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


def collect_gpu() -> list[dict[str, Any]] | None:
    """NVIDIA GPU（需要 nvidia-smi）。"""
    output = run_command(
        [
            "nvidia-smi",
            "--query-gpu=name,utilization.gpu,temperature.gpu,memory.used,memory.total",
            "--format=csv,noheader,nounits",
        ],
        timeout=3.0,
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


def collect_containers(timeout: float = 4.0) -> dict[str, Any] | None:
    """Docker 容器概览（需要 docker CLI 与访问权限）。"""
    output = run_command(
        ["docker", "ps", "-a", "--format", "{{.Names}}\t{{.State}}\t{{.Image}}"],
        timeout=timeout,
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
    sampled_at = time.monotonic()

    processes: dict[int, dict[str, Any]] = {}
    process_sampled_at = sampled_at
    if include_processes:
        processes = errors.call("进程采样", read_process_table, {})
        process_sampled_at = time.monotonic()

    return {
        "cpu_times": cpu_times,
        "net": net,
        "disk_io": disk_io,
        "processes": processes,
        "sampled_at": sampled_at,
        "process_sampled_at": process_sampled_at,
        "errors": errors.items,
    }


def _collect_static(
    errors: _Errors,
    *,
    deep: bool,
    extended_metrics: bool,
    disk_path: str,
    interface: str,
    include_virtual_interfaces: bool,
) -> dict[str, Any]:
    """所有与双次采样无关的采集，统一在单个工作线程内完成。"""
    static: dict[str, Any] = {}
    static["host"] = errors.call("系统信息", collect_host, {})
    static["scope"] = collect_scope(static["host"])
    static["cpu_static"] = errors.call("CPU 型号", collect_cpu_static, {})
    static["memory"] = errors.call("内存", collect_memory, {"memory": {}, "swap": {}})
    static["load"] = errors.call("负载", collect_load, {"load1": 0.0, "load5": 0.0, "load15": 0.0})
    static["uptime"] = errors.call("运行时长", collect_uptime, (0.0, 0.0))
    static["partitions"] = errors.call("磁盘分区", collect_partitions, [], disk_path)
    static["connections"] = errors.call("网络连接", collect_connections, {})
    static["interfaces"] = errors.call(
        "网卡",
        collect_net_interfaces,
        [],
        interface,
        include_virtual=include_virtual_interfaces,
    )
    collect_extended = deep and extended_metrics
    static["temperature"] = (
        errors.call("温度", collect_temperature, None) if collect_extended else None
    )
    static["gpu"] = errors.call("GPU", collect_gpu, None) if collect_extended else None
    static["containers"] = (
        errors.call("容器", collect_containers, None) if collect_extended else None
    )
    static["battery"] = (
        errors.call("电池", collect_battery, None) if collect_extended else None
    )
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
            interface=interface,
            include_virtual_interfaces=include_virtual_interfaces,
        )
    )

    before = await asyncio.to_thread(
        _probe_dynamic, interface, include_virtual_interfaces, include_process_details
    )
    await asyncio.sleep(interval)
    after = await asyncio.to_thread(
        _probe_dynamic, interface, include_virtual_interfaces, include_process_details
    )

    static = await static_task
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

    load = static.get("load") or {"load1": 0.0, "load5": 0.0, "load15": 0.0}
    load["percent"] = load["load1"] / cores * 100 if cores else 0.0

    memory = static.get("memory") or {}
    mem_total = (memory.get("memory") or {}).get("total", 0)

    net_sent, net_recv = after["net"]
    prev_sent, prev_recv = before["net"]
    upload_rate = max(net_sent - prev_sent, 0) / elapsed
    download_rate = max(net_recv - prev_recv, 0) / elapsed

    disk_read, disk_write = after["disk_io"]
    prev_read, prev_write = before["disk_io"]

    process_info: dict[str, Any] = {}
    if process_mode == "count":
        process_info = {"processes": count_processes(), "threads": 0, "top": []}
    elif process_mode == "details":
        process_info = process_summary(after["processes"])
        process_info["top"] = top_processes(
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
        "cpu": {
            "model": cpu_static.get("model", ""),
            "logical_cores": cpu_static.get("logical_cores", cores),
            "physical_cores": cpu_static.get("physical_cores", cores),
            "mhz": cpu_static.get("mhz", 0.0),
            "cache_kb": cpu_static.get("cache_kb", 0),
            "usage": round(cpu_usage, 1),
            "per_core": [round(item, 1) for item in per_core],
        },
        "load": load,
        "memory": memory.get("memory", {}),
        "swap": memory.get("swap", {}),
        "partitions": static["partitions"],
        "disk_io": {
            "total_read": disk_read,
            "total_write": disk_write,
            "read_rate": max(disk_read - prev_read, 0) / elapsed,
            "write_rate": max(disk_write - prev_write, 0) / elapsed,
        },
        "network": {
            "sent": net_sent,
            "received": net_recv,
            "upload_rate": upload_rate,
            "download_rate": download_rate,
            "interfaces": static["interfaces"],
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
