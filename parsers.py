"""纯文本解析层：把 /proc 伪文件内容解析成结构化数据。

本模块只做「文本/数值 -> 数据」的转换，不持有任何 I/O 能力：

* 不读文件、不执行子进程、不调用 ``time`` / ``random`` 等带副作用的接口；
* 所有输入都以 ``str`` 形参由调用方（``collector.py`` 的 I/O 层）传入；
* 因此可以脱离 Linux 与 AstrBot 单独测试，也便于上层用 mock 替换
  ``collector.read_text`` 后复用同一套解析逻辑。

各函数对 /proc 格式的假设写在函数 docstring 里，解析失败一律「跳过该行」
而不是抛异常，与拆分前的 collector.py 行为保持一致。
"""

from __future__ import annotations

import re
from typing import Any

# /proc/diskstats 的扇区计数单位（内核固定按 512 字节扇区统计）
SECTOR_SIZE = 512

# 容器 / 虚拟化产生的网卡，默认不计入「服务器流量」，避免 docker、veth 干扰
VIRTUAL_IFACE_PREFIXES = ("veth", "docker", "br-", "virbr", "tun", "tap", "vmnet", "lo")
# 整盘设备名（含分区时会被排除），用于磁盘 IO 统计
WHOLE_DISK_RE = re.compile(r"^(sd[a-z]+|vd[a-z]+|xvd[a-z]+|hd[a-z]+|nvme\d+n\d+|mmcblk\d+)$")
# 主机只有这类虚拟 / 聚合设备（无物理整盘）时的磁盘 IO 回退统计对象
VIRTUAL_DISK_RE = re.compile(r"^(dm-\d+|md\d+|rbd\d+)$")


def parse_cpu_times(text: str) -> list[list[int]]:
    """解析 /proc/stat 的 cpu 行，返回 [[idle, total], ...]，索引 0 为整机。

    格式假设：每行形如 ``cpu  3357 0 4313 1362393 ...``，第一个字段是标签
    （``cpu`` 整机、``cpu0``/``cpu1`` 各核心），其后依次是 user、nice、system、
    idle、iowait、irq、softirq、steal 等 jiffies 计数。``idle`` 取
    idle + iowait，``total`` 取所有计数字段之和。

    遇到第一条不以 ``cpu`` 开头的行（intr / ctxt / btime 等）立即停止，
    因此结果里只包含 cpu 行；字段数少于 5 的残缺行会被跳过。
    """
    result: list[list[int]] = []
    for line in text.splitlines():
        if not line.startswith("cpu"):
            break
        parts = line.split()
        if len(parts) < 5:
            continue
        values = [int(item) for item in parts[1:]]
        idle = values[3] + (values[4] if len(values) > 4 else 0)  # idle + iowait
        result.append([idle, sum(values)])
    return result


def parse_meminfo(text: str) -> dict[str, int]:
    """解析 /proc/meminfo，返回 {字段名: 字节数}。

    格式假设：每行形如 ``MemTotal:       16384000 kB``，冒号前是字段名，
    冒号后第一个 token 是整数、单位是 kB，因此统一乘 1024 折算成字节。
    保持拆分前的既有口径：``HugePages_Total`` 这类不带单位的整数行同样
    按 kB 处理（其值通常为 0，不影响结果）；字段名后没有数字的行直接跳过。
    """
    info: dict[str, int] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        fields = rest.split()
        if fields:
            try:
                info[key] = int(fields[0]) * 1024
            except ValueError:
                continue
    return info


def compute_memory(meminfo: dict[str, int]) -> dict[str, dict[str, Any]]:
    """由 ``parse_meminfo`` 的结果推导内存 / SWAP 指标（单位字节）。

    口径说明：
    * ``available`` 优先用 MemAvailable（内核 3.14+）；字段缺失时退化为
      MemFree + Buffers + Cached，避免老内核上可用内存恒为 0；
    * ``cached`` = Cached + SReclaimable - Shmem，扣除 tmpfs 等不可回收部分，
      并下限截断到 0；
    * ``used`` = total - available（与 free 命令的 used 口径一致）；
    * 各 ``percent`` 在总量为 0 时返回 0.0，避免除零。

    这里不写 ``memory["source"]``：默认来源 "proc" 由 I/O 层
    （``collector.collect_memory``）标注，容器内再由 ``apply_cgroup_memory``
    改写为 "cgroup"，保证来源标记与「是否真的读了 /proc」绑定。
    """
    total = meminfo.get("MemTotal", 0)
    available = meminfo.get("MemAvailable")
    if available is None:
        available = (
            meminfo.get("MemFree", 0)
            + meminfo.get("Buffers", 0)
            + meminfo.get("Cached", 0)
        )
    cached = max(
        meminfo.get("Cached", 0)
        + meminfo.get("SReclaimable", 0)
        - meminfo.get("Shmem", 0),
        0,
    )
    buffers = meminfo.get("Buffers", 0)
    used = max(total - available, 0)

    swap_total = meminfo.get("SwapTotal", 0)
    swap_free = meminfo.get("SwapFree", 0)
    swap_used = max(swap_total - swap_free, 0)

    return {
        "memory": {
            "total": total,
            "used": used,
            "available": available,
            "free": meminfo.get("MemFree", 0),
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


def parse_diskstats(text: str) -> tuple[int, int]:
    """解析 /proc/diskstats，返回整盘累计 (读字节, 写字节)。

    格式假设：每行由空格分隔，第 3 个字段（索引 2）是设备名；索引 5 是
    「已读扇区数」，索引 9 是「已写扇区数」，1 扇区 = ``SECTOR_SIZE`` 字节，
    因此字段数少于 10 的行无法解析、直接跳过。

    只累加 ``WHOLE_DISK_RE`` 匹配的整盘（``sda1`` 这类分区名不匹配，避免
    同一份 IO 被整盘和分区重复计数）。若所有行里一张整盘都没匹配到
    （例如只有 LVM / RAID / 云盘的主机），回退累加 ``VIRTUAL_DISK_RE``
    匹配的 dm-/md/rbd 设备，否则这类主机的磁盘 IO 会恒为 0。
    """
    read_bytes = write_bytes = 0
    fallback_read = fallback_write = 0
    matched = False
    for line in text.splitlines():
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


def parse_net_dev(
    text: str, interface: str = "", include_virtual: bool = False
) -> dict[str, tuple[int, int]]:
    """解析 /proc/net/dev，返回 {网卡名: (发送字节, 接收字节)}。

    格式假设：前两行是标题（``Inter-|`` 与 ``face |bytes``），之后每行形如
    ``eth0: 1234 0 0 ...（共 8 个接收字段）... 8 个发送字段``；冒号后的
    第 1 个字段（索引 0）是接收字节，第 9 个字段（索引 8）是发送字节。

    过滤口径与拆分前完全一致：
    * 显式指定 ``interface`` 时只保留该网卡，且不做虚拟网卡过滤
      （``network_interface="lo"`` 仍可正常采集）；
    * 未指定时始终跳过 ``lo``；``include_virtual=False`` 时再跳过
      ``VIRTUAL_IFACE_PREFIXES`` 开头的虚拟网卡（veth / docker / br- 等）；
    * 字段不足或无法转成整数的行直接跳过。
    """
    result: dict[str, tuple[int, int]] = {}
    for line in text.splitlines()[2:]:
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
            if not include_virtual and name.startswith(VIRTUAL_IFACE_PREFIXES):
                continue
        fields = rest.split()
        try:
            result[name] = (int(fields[8]), int(fields[0]))
        except (IndexError, ValueError):
            continue
    return result


def parse_connection_text(text: str) -> tuple[int, dict[str, int]]:
    """解析单个 /proc/net/{tcp,tcp6,udp,udp6} 文件。

    返回 ``(数据行数, {"established": n, "listen": n, "time_wait": n})``。
    格式假设：第 1 行是标题，其余每行是一条套接字记录，字段以空格分隔，
    第 4 个字段（索引 3）是十六进制状态码：``01``=ESTABLISHED、
    ``0A``=LISTEN、``06``=TIME_WAIT，其它状态不计数；字段少于 4 的行跳过。

    状态在这里统一解析，是否采用由上层按文件类型决定：``collect_connections``
    只对 tcp / tcp6 累加状态，udp 文件仅统计行数（与拆分前一致）。
    """
    rows = text.splitlines()[1:]
    counts = {"established": 0, "listen": 0, "time_wait": 0}
    for line in rows:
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
    return len(rows), counts


def decode_mount_field(value: str) -> str:
    """解码 /proc/mounts 中的内核八进制转义（如 040=空格、011=制表符、012=换行、134=反斜杠）。"""
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), value)


def sanitize_field(value: str, limit: int = 200) -> str:
    """清理挂载点 / 设备名中的控制字符与换行，避免破坏文本报告格式。"""
    cleaned = "".join(char if char.isprintable() else "?" for char in str(value))
    return cleaned.strip()[:limit]
