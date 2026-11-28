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

try:  # fcntl 仅 Linux 提供；非 Linux 平台导入本模块时不应失败
    import fcntl  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - 非 Linux 环境
    fcntl = None  # type: ignore[assignment]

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
# 容器 / 虚拟化产生的网卡，默认不计入「服务器流量」，避免 docker、veth 干扰
VIRTUAL_IFACE_PREFIXES = ("veth", "docker", "br-", "virbr", "tun", "tap", "vmnet", "lo")
# 整盘设备名（含分区时会被排除），用于磁盘 IO 统计
WHOLE_DISK_RE = re.compile(r"^(sd[a-z]+|vd[a-z]+|xvd[a-z]+|hd[a-z]+|nvme\d+n\d+|mmcblk\d+)$")
# 主机只有这类虚拟 / 聚合设备（无物理整盘）时的磁盘 IO 回退统计对象
VIRTUAL_DISK_RE = re.compile(r"^(dm-\d+|md\d+|rbd\d+)$")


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


def decode_mount_field(value: str) -> str:
    """解码 /proc/mounts 中的内核八进制转义（如 040=空格、011=制表符、012=换行、134=反斜杠）。"""
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), value)


def sanitize_field(value: str, limit: int = 200) -> str:
    """清理挂载点 / 设备名中的控制字符与换行，避免破坏文本报告格式。"""
    cleaned = "".join(char if char.isprintable() else "?" for char in str(value))
    return cleaned.strip()[:limit]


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

    没有匹配 WHOLE_DISK_RE 的物理整盘时，回退统计 dm-/md/rbd 这类
    聚合 / 虚拟设备，避免这类主机的磁盘 IO 恒为 0。
    """
    read_bytes = write_bytes = 0
    fallback_read = fallback_write = 0
    matched = False
    for line in read_text(PROC_DISKSTATS).splitlines():
        fields = line.split()
        if len(fields) < 10:
            continue
        name = fields[2]
        whole = WHOLE_DISK_RE.match(name)
        if not whole and not VIRTUAL_DISK_RE.match(name):
            continue
        try:
            read_val = int(fields[5]) * SECTOR_SIZE
            write_val = int(fields[9]) * SECTOR_SIZE
        except ValueError:
            continue
        if whole:
            matched = True
            read_bytes += read_val
            write_bytes += write_val
        else:
            fallback_read += read_val
            fallback_write += write_val
    if matched:
        return read_bytes, write_bytes
    return fallback_read, fallback_write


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

    只有显式配置 interface 时才会统计 lo；未配置时始终排除回环网卡，
    避免 network_interface="lo" 因提前跳过而永远得到 0。
    """
    result: dict[str, tuple[int, int]] = {}
    try:
        lines = read_text(PROC_NET_DEV).splitlines()[2:]
    except OSError:
        return result
    for line in lines:
        name, _, rest = line.partition(":")
        name = name.strip()
        if not name:
            continue
        if interface:
            if name != interface:
                continue
        else:
            if name == "lo":
                continue
            if not include_virtual and is_virtual_interface(name):
                continue
        fields = rest.split()
        try:
            result[name] = (int(fields[8]), int(fields[0]))
        except (IndexError, ValueError):
            continue
    return result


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
    static["temperature"] = (
        errors.call("温度", collect_temperature, None) if collect_extended else None
    )
    static["gpu"] = (
        errors.call("GPU", collect_gpu, None, errors=errors) if collect_extended else None
    )
    static["containers"] = (
        errors.call("容器", collect_containers, None, errors=errors)
        if collect_extended
        else None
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

    load = static.get("load") or {"load1": 0.0, "load5": 0.0, "load15": 0.0}
    load["percent"] = load["load1"] / cores * 100 if cores else 0.0

    memory = static.get("memory") or {}
    mem_total = (memory.get("memory") or {}).get("total", 0)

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
