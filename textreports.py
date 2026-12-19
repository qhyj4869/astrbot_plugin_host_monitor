"""文本状态输出。

`build_compact_report` 输出概览，`build_detail_report` 输出详情。
本模块只格式化数据，不执行 I/O。
"""

from __future__ import annotations

import re
import time
from typing import Any

from .collector import (
    format_duration,
    format_network_rate,
    format_uptime_dhms,
    human_bytes,
    human_rate,
)

_LTS_RE = re.compile(r"\s*LTS$")
_TITLE_RULE = "─" * 24
DEVELOPER_LINE = "全栈开发:轻侯雨筠"


def os_version(snapshot: dict[str, Any]) -> str:
    """发行版名称（去掉末尾 LTS）；取不到时回退为 Linux。"""
    host = snapshot.get("host") or {}
    pretty = _LTS_RE.sub("", str(host.get("os") or "")).strip()
    return pretty or "Linux"


def snapshot_time(snapshot: dict[str, Any]) -> str:
    """数据时间：取快照的 collected_at（collector 中为 time.time() 时间戳）。

    快照可能被缓存（最长约 30s），用渲染时刻冒充数据时间会误导读者；
    collected_at 缺失时才回退到当前时间。
    """
    stamp = snapshot.get("collected_at")
    if isinstance(stamp, (int, float)) and stamp > 0:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stamp))
    return time.strftime("%Y-%m-%d %H:%M:%S")


def storage_totals(snapshot: dict[str, Any]) -> tuple[float, float, float, float]:
    """把所有真实分区的容量累加起来：返回 (使用率, 已用, 剩余, 总计)。"""
    used = avail = total = 0.0
    for item in snapshot.get("partitions") or []:
        used += float(item.get("used", 0))
        avail += float(item.get("avail", 0))
        total += float(item.get("total", 0))
    return (used / total * 100 if total else 0.0), used, avail, total


# --------------------------------------------------------------------------- #
# 1. 状态概览（/服务器状态）
# --------------------------------------------------------------------------- #
def build_compact_report(
    snapshot: dict[str, Any], *, network_rate_unit: str = "mib"
) -> str:
    """生成状态概览。"""
    cpu = snapshot.get("cpu") or {}
    host = snapshot.get("host") or {}
    load = snapshot.get("load") or {}
    memory = snapshot.get("memory") or {}
    swap = snapshot.get("swap") or {}
    network = snapshot.get("network") or {}
    processes = snapshot.get("processes") or {}
    connections = snapshot.get("connections") or {}

    mem_total = memory.get("total", 0)
    mem_used = memory.get("used", 0)
    swap_total = swap.get("total", 0)
    storage_percent, storage_used, storage_avail, storage_total = storage_totals(snapshot)

    lines = [
        "服务状态",
        _TITLE_RULE,
        f"系统版本:{os_version(snapshot)}",
        f"内核版本:{host.get('kernel') or '未知'}",
        f"CPU型号:{cpu.get('model') or '未知处理器'}",
        "",
        "运行负载:{percent:.0f}% ({l1:.2f} / {l5:.2f} / {l15:.2f})".format(
            percent=load.get("percent", 0.0),
            l1=load.get("load1", 0.0),
            l5=load.get("load5", 0.0),
            l15=load.get("load15", 0.0),
        ),
        f"CPU利用:{cpu.get('usage', 0.0):.0f}% {cpu.get('logical_cores', 0)}核心",
        f"运行内存:{memory.get('percent', 0.0):.0f}% ("
        f"{human_bytes(mem_used)}/{human_bytes(mem_total)})",
    ]
    if swap_total:
        lines.append(
            f"虚拟内存:{swap.get('percent', 0.0):.0f}% ("
            f"{human_bytes(swap.get('used', 0))}/{human_bytes(swap_total)})"
        )
    else:
        lines.append("虚拟内存:未启用 (0B/0B)")

    lines.append("")
    if storage_total:
        lines.append(
            f"存储空间:{storage_percent:.0f}% ("
            f"{human_bytes(storage_used)}/{human_bytes(storage_avail)}/"
            f"{human_bytes(storage_total)})"
        )
    else:
        lines.append("存储空间:读取失败")

    lines.append(
        f"网络流量:上传 {human_bytes(network.get('sent', 0))}"
        f"　下载 {human_bytes(network.get('received', 0))}"
    )
    lines.append(
        f"网络速率:上传 {format_network_rate(network.get('upload_rate', 0.0), network_rate_unit)}"
        f"　下载 {format_network_rate(network.get('download_rate', 0.0), network_rate_unit)}"
    )
    lines.append(f"运行进程:{processes.get('processes', 0)}个")
    lines.append(f"网络连接:{connections.get('total', 0)}个")
    lines.append("")
    lines.append(f"运行环境:{(snapshot.get('scope') or {}).get('label', '未知')}")
    lines.append(f"当前时间:{snapshot_time(snapshot)}")
    lines.append(f"开机时长:{format_uptime_dhms(snapshot.get('uptime', 0.0))}")
    lines.append(DEVELOPER_LINE)
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 2. 状态详情
# --------------------------------------------------------------------------- #
def _section_system(snapshot: dict[str, Any]) -> list[str]:
    host = snapshot.get("host") or {}
    cpu = snapshot.get("cpu") or {}
    virtualization = host.get("virtualization") or "物理机"

    freq = f" / {cpu['mhz'] / 1000:.2f}GHz" if cpu.get("mhz") else ""
    core_text = f"{cpu.get('logical_cores', 0)} 核心{freq}"
    if cpu.get("physical_cores") and cpu["physical_cores"] != cpu.get("logical_cores"):
        core_text = f"{cpu['physical_cores']} 物理核 / {cpu['logical_cores']} 线程{freq}"

    boot_time = snapshot.get("boot_time") or 0
    boot_text = (
        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(boot_time)) if boot_time else "未知"
    )

    return [
        "【系统信息】",
        f" 运行环境:{(snapshot.get('scope') or {}).get('label', '未知')}",
        f" 系统版本:{host.get('os') or '未知'}",
        f" 内核版本:{host.get('kernel') or '未知'}（{host.get('arch') or '未知架构'}）",
        f" CPU型号:{cpu.get('model') or '未知处理器'} · {core_text}",
        f" 虚拟架构:{virtualization}",
        f" 运行时间:{format_duration(snapshot.get('uptime', 0.0))}",
        f" 启动时间:{boot_text}",
        f" 系统时间:{snapshot_time(snapshot)}",
    ]


def _section_resource(snapshot: dict[str, Any]) -> list[str]:
    cpu = snapshot.get("cpu") or {}
    load = snapshot.get("load") or {}
    memory = snapshot.get("memory") or {}
    swap = snapshot.get("swap") or {}

    lines = [
        "【资源概览】",
        f" 系统负载:{load.get('percent', 0.0):.0f}% "
        f"({load.get('load1', 0.0):.2f} / {load.get('load5', 0.0):.2f} / "
        f"{load.get('load15', 0.0):.2f})",
    ]

    cpu_line = f" CPU利用:{cpu.get('usage', 0.0):.0f}%"
    extras: list[str] = []
    quota_cores = cpu.get("quota_cores")
    if quota_cores:
        extras.append(f"配额 {quota_cores:g} 核 / 宿主机 {cpu.get('logical_cores', 0)} 核")
    per_core = cpu.get("per_core") or []
    if per_core:
        shown = " ".join(f"{value:.0f}%" for value in per_core[:8])
        if len(per_core) > 8:
            shown += f" …共{len(per_core)}核"
        extras.append(f"各核心 {shown}")
    if extras:
        cpu_line += f" ({'，'.join(extras)})"
    lines.append(cpu_line)

    mem_total = memory.get("total", 0)
    mem_text = f"{human_bytes(memory.get('used', 0))}/{human_bytes(mem_total)}"
    if mem_total:
        mem_text += (
            f"，可用 {human_bytes(memory.get('available', 0))}"
            f"，缓存 {human_bytes(memory.get('cached', 0))}"
        )
    lines.append(f" 运行内存:{memory.get('percent', 0.0):.0f}% ({mem_text})")
    if swap.get("total"):
        lines.append(
            f" 虚拟内存:{swap.get('percent', 0.0):.0f}% ("
            f"{human_bytes(swap.get('used', 0))}/{human_bytes(swap.get('total', 0))})"
        )
    else:
        lines.append(" 虚拟内存:未启用")
    return lines


# 状态详情默认展示的挂载点：根目录与挂载的数据盘。
# 规范常量定义在此处，renderer.py 通过 `from .textreports import
# DEFAULT_PARTITION_MOUNTS` 复用，避免两处硬编码漂移。
DEFAULT_PARTITION_MOUNTS = ("/", "/data")
# 兼容旧名称
DETAIL_PARTITION_MOUNTS = DEFAULT_PARTITION_MOUNTS


def _section_disk(
    snapshot: dict[str, Any], max_partitions: int = 8, disk_path: str = "/"
) -> list[str]:
    mounts = tuple(dict.fromkeys((disk_path, *DEFAULT_PARTITION_MOUNTS)))
    partitions = [
        item
        for item in (snapshot.get("partitions") or [])
        if item.get("mountpoint") in mounts
    ]
    disk_io = snapshot.get("disk_io") or {}
    if not partitions:
        return ["【磁盘分区】", " 未检测到可用分区"]
    lines = [f"【磁盘分区】共 {len(partitions)} 个"]
    for item in partitions[:max_partitions]:
        fstype = item.get("fstype") or "-"
        lines.append(
            f" {item['device']} → 被挂载到 {item['mountpoint']}（{fstype}）"
            f"　{item['percent']:.0f}%"
            f"　{human_bytes(item['used'])}/{human_bytes(item['total'])}"
        )
    if len(partitions) > max_partitions:
        lines.append(f" 另有 {len(partitions) - max_partitions} 个分区未展示")
    lines.append(
        f" 磁盘 IO:读取 {human_rate(disk_io.get('read_rate', 0.0))}　"
        f"写入 {human_rate(disk_io.get('write_rate', 0.0))}　"
        f"（累计 读取 {human_bytes(disk_io.get('total_read', 0))} / "
        f"写入 {human_bytes(disk_io.get('total_write', 0))}）"
    )
    return lines


def _section_container(snapshot: dict[str, Any]) -> list[str]:
    """容器数量与 Docker 虚拟网络；插件自身在容器内时输出不存在值。"""
    containers = snapshot.get("containers")
    if not containers:
        return ["【容器信息】", " 容器数量:未知", " 虚拟网桥:未知"]
    if containers.get("in_container"):
        return ["【容器信息】", " 容器数量:不存在值", " 虚拟网桥:不存在值"]
    if containers.get("available"):
        total_text = f"{containers.get('total', 0)}个"
    else:
        total_text = "未检测到 Docker"
    lines = [
        "【容器信息】",
        f" 容器数量:{total_text}",
        f" 虚拟网桥:{containers.get('networks', 0)}个",
    ]
    items = containers.get("items") or []
    abnormal = [
        f"{item.get('name', '?')}({item.get('state') or '未知'})"
        for item in items
        if str(item.get("state") or "").lower() != "running"
    ]
    if abnormal:
        lines.append(f" 异常容器:{'、'.join(abnormal[:6])}")
    return lines


def _section_network(
    snapshot: dict[str, Any], network_rate_unit: str = "mib"
) -> list[str]:
    network = snapshot.get("network") or {}
    connections = snapshot.get("connections") or {}

    lines = ["【网络统计】"]
    lines.append(
        f" 累计流量:上传 {human_bytes(network.get('sent', 0))}"
        f"　下载 {human_bytes(network.get('received', 0))}"
    )
    lines.append(
        f" 当前速率:上传 {format_network_rate(network.get('upload_rate', 0.0), network_rate_unit)}　"
        f"下载 {format_network_rate(network.get('download_rate', 0.0), network_rate_unit)}"
    )
    if connections:
        lines.append(
            f" 连接数量:{connections.get('total', 0)} 个"
            f"（TCP {connections.get('tcp', 0)} / UDP {connections.get('udp', 0)}"
            f"；已经建立 {connections.get('established', 0)}"
            f" / 正在监听 {connections.get('listen', 0)}"
            f" / 时间等待 {connections.get('time_wait', 0)}）"
        )
    return lines


def _section_process(snapshot: dict[str, Any], top_n: int = 5, sort_key: str = "cpu") -> list[str]:
    processes = snapshot.get("processes") or {}
    top = processes.get("top") or []
    label = "内存" if sort_key == "memory" else "CPU"
    lines = [
        f"【进程信息】{processes.get('processes', 0)} 个进程 / {processes.get('threads', 0)} 个线程"
    ]
    if not top:
        lines.append(" 未获取到进程排行")
        return lines
    lines.append(f" Top {min(top_n, len(top))}（按{label}）:")
    for index, item in enumerate(top[:top_n], start=1):
        cpu_part = f"{item.get('cpu_percent', 0.0):.1f}%"
        mem_part = f"{human_bytes(item.get('memory', 0))}（{item.get('memory_percent', 0.0):.1f}%）"
        lines.append(f"  {index}. {item.get('name', '?')}　CPU {cpu_part}　RAM {mem_part}")
    return lines


def build_detail_report(
    snapshot: dict[str, Any],
    *,
    top_n: int = 5,
    process_sort_key: str = "cpu",
    max_partitions: int = 8,
    disk_path: str = "/",
    sections: dict[str, bool] | None = None,
    network_rate_unit: str = "mib",
) -> str:
    """生成状态详情。"""
    sections = sections or {}
    blocks: list[list[str]] = [["服务状态", _TITLE_RULE]]

    if sections.get("system", True):
        blocks.append(_section_system(snapshot))
    if sections.get("resource", True):
        blocks.append(_section_resource(snapshot))
    if sections.get("disk", True):
        blocks.append(
            _section_disk(snapshot, max_partitions=max_partitions, disk_path=disk_path)
        )
    if sections.get("container", True):
        blocks.append(_section_container(snapshot))
    if sections.get("network", True):
        blocks.append(_section_network(snapshot, network_rate_unit=network_rate_unit))
    if sections.get("process", True):
        blocks.append(_section_process(snapshot, top_n=top_n, sort_key=process_sort_key))

    errors = snapshot.get("errors") or []
    if errors and sections.get("errors", True):
        blocks.append(["【采集错误】", *[f" ！{item}" for item in errors[:5]]])

    blocks.append([DEVELOPER_LINE])
    return "\n".join("\n".join(block) for block in blocks if block)
