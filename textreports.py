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
    format_uptime_dhms,
    human_bytes,
    human_rate,
)

_LTS_RE = re.compile(r"\s*LTS$")
_TITLE_RULE = "─" * 24


def progress_bar(percent: float, width: int = 10) -> str:
    """文本进度条：42% -> ████░░░░░░"""
    ratio = max(0.0, min(100.0, float(percent))) / 100
    filled = int(round(ratio * width))
    return "█" * filled + "░" * (width - filled)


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
def build_compact_report(snapshot: dict[str, Any]) -> str:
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
        "主机状态",
        _TITLE_RULE,
        f"系统版本:{os_version(snapshot)}",
        f"内核版本:{host.get('kernel') or '未知'}",
        "运行负载:{percent:.0f}% ({l1:.2f}，{l5:.2f}，{l15:.2f})".format(
            percent=load.get("percent", 0.0),
            l1=load.get("load1", 0.0),
            l5=load.get("load5", 0.0),
            l15=load.get("load15", 0.0),
        ),
        f"CPU使用:{cpu.get('usage', 0.0):.0f}% {cpu.get('logical_cores', 0)}核心",
        f"CPU型号:{cpu.get('model') or '未知处理器'}",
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

    if storage_total:
        lines.append(
            f"存储空间:{storage_percent:.0f}% ("
            f"{human_bytes(storage_used)}/{human_bytes(storage_avail)}/"
            f"{human_bytes(storage_total)})"
        )
    else:
        lines.append("存储空间:读取失败")

    lines.append(
        f"累计流量:{human_bytes(network.get('sent', 0))}/"
        f"{human_bytes(network.get('received', 0))}"
    )
    lines.append(
        f"网络速率:上传 {human_rate(network.get('upload_rate', 0.0))}"
        f"　下载 {human_rate(network.get('download_rate', 0.0))}"
    )
    lines.append(f"运行进程:{processes.get('processes', 0)}个")
    lines.append(f"网络连接:{connections.get('total', 0)}个")
    lines.append(f"数据范围:{(snapshot.get('scope') or {}).get('label', '未知')}")
    lines.append(f"当前时间:{snapshot_time(snapshot)}")
    lines.append(f"开机时长:{format_uptime_dhms(snapshot.get('uptime', 0.0))}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 2. 状态详情
# --------------------------------------------------------------------------- #
def _section_system(snapshot: dict[str, Any]) -> list[str]:
    host = snapshot.get("host") or {}
    cpu = snapshot.get("cpu") or {}
    hardware = " ".join(
        part for part in (host.get("vendor"), host.get("product")) if part
    ).strip()
    if host.get("virtualization"):
        hardware = f"{hardware}（{host['virtualization']}）".strip()

    freq = f" / {cpu['mhz'] / 1000:.2f}GHz" if cpu.get("mhz") else ""
    core_text = f"{cpu.get('logical_cores', 0)} 核{freq}"
    if cpu.get("physical_cores") and cpu["physical_cores"] != cpu.get("logical_cores"):
        core_text = f"{cpu['physical_cores']} 物理核 / {cpu['logical_cores']} 线程{freq}"

    boot_time = snapshot.get("boot_time") or 0
    boot_text = (
        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(boot_time)) if boot_time else "未知"
    )

    lines = [
        "【系统信息】",
        f" 数据范围:{(snapshot.get('scope') or {}).get('label', '未知')}",
        f" 操作系统:{host.get('os') or '未知'}",
        f" 内核版本:{host.get('kernel') or '未知'}（{host.get('arch') or '未知架构'}）",
        f" 处理器:{cpu.get('model') or '未知处理器'} · {core_text}",
    ]
    if hardware:
        lines.append(f" 硬件:{hardware}")
    lines.append(f" 运行时长:{format_duration(snapshot.get('uptime', 0.0))}（开机于 {boot_text}）")
    lines.append(f" 系统时间:{snapshot_time(snapshot)}")
    return lines


def _section_resource(snapshot: dict[str, Any]) -> list[str]:
    cpu = snapshot.get("cpu") or {}
    load = snapshot.get("load") or {}
    memory = snapshot.get("memory") or {}
    swap = snapshot.get("swap") or {}
    cores = cpu.get("logical_cores") or 0

    lines = ["【资源概览】"]
    lines.append(
        f" CPU　[{progress_bar(cpu.get('usage', 0.0))}] {cpu.get('usage', 0.0):.0f}%"
        f"　负载 {load.get('load1', 0.0):.2f} / {load.get('load5', 0.0):.2f} / {load.get('load15', 0.0):.2f}"
        f"（{load.get('percent', 0.0):.0f}% × {cores} 核）"
    )
    mem_total = memory.get("total", 0)
    mem_text = f"{human_bytes(memory.get('used', 0))} / {human_bytes(mem_total)}"
    if mem_total:
        mem_text += f"（可用 {human_bytes(memory.get('available', 0))}，缓存 {human_bytes(memory.get('cached', 0))}）"
    lines.append(
        f" 内存　[{progress_bar(memory.get('percent', 0.0))}] "
        f"{memory.get('percent', 0.0):.0f}%　{mem_text}"
    )
    if swap.get("total"):
        lines.append(
            f" SWAP　[{progress_bar(swap.get('percent', 0.0))}] "
            f"{swap.get('percent', 0.0):.0f}%　"
            f"{human_bytes(swap.get('used', 0))} / {human_bytes(swap.get('total', 0))}"
        )
    else:
        lines.append(" SWAP　[░░░░░░░░░░] 未启用")

    if cpu.get("per_core"):
        cores_text = " ".join(f"{value:.0f}%" for value in cpu["per_core"][:16])
        lines.append(f" 各核心:{cores_text}")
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
            f" {item['device']} → {item['mountpoint']}（{fstype}）"
            f"　[{progress_bar(item['percent'])}] {item['percent']:.0f}%"
            f"　{human_bytes(item['used'])}/{human_bytes(item['total'])}"
        )
    if len(partitions) > max_partitions:
        lines.append(f" 另有 {len(partitions) - max_partitions} 个分区未展示")
    lines.append(
        f" 磁盘 IO:读 {human_rate(disk_io.get('read_rate', 0.0))}　"
        f"写 {human_rate(disk_io.get('write_rate', 0.0))}　"
        f"（累计 读 {human_bytes(disk_io.get('total_read', 0))} / "
        f"写 {human_bytes(disk_io.get('total_write', 0))}）"
    )
    return lines


def _section_extended(snapshot: dict[str, Any]) -> list[str]:
    """展示可选的温度、GPU、容器和电池指标。"""
    lines = ["【扩展指标】"]
    temperature = snapshot.get("temperature") or {}
    if temperature:
        hottest = temperature.get("hottest") or {}
        lines.append(
            f" 温度:{hottest.get('celsius', 0):.1f}°C"
            f"（{hottest.get('label', '未知传感器')}，"
            f"平均 {temperature.get('average', 0):.1f}°C）"
        )
    gpus = snapshot.get("gpu") or []
    for index, gpu in enumerate(gpus, start=1):
        lines.append(
            f" GPU {index}:{gpu.get('name', 'NVIDIA GPU')}　"
            f"占用 {gpu.get('utilization', 0):.0f}%　"
            f"温度 {gpu.get('temperature', 0):.0f}°C　"
            f"显存 {human_bytes(gpu.get('memory_used', 0))}/"
            f"{human_bytes(gpu.get('memory_total', 0))}"
        )
    containers = snapshot.get("containers") or {}
    if containers:
        lines.append(
            f" Docker:运行 {containers.get('running', 0)} / "
            f"总计 {containers.get('total', 0)}，"
            f"停止 {containers.get('stopped', 0)}"
        )
    battery = snapshot.get("battery") or {}
    if battery:
        lines.append(
            f" 电池:{battery.get('percent', 0)}%　"
            f"{battery.get('status') or '未知状态'}"
        )
    return lines if len(lines) > 1 else []


def _section_network(snapshot: dict[str, Any]) -> list[str]:
    network = snapshot.get("network") or {}
    connections = snapshot.get("connections") or {}

    lines = ["【网络统计】"]
    lines.append(
        f" 累计流量:↑ {human_bytes(network.get('sent', 0))}　↓ {human_bytes(network.get('received', 0))}"
    )
    lines.append(
        f" 当前速率:↑ {human_rate(network.get('upload_rate', 0.0))}　"
        f"↓ {human_rate(network.get('download_rate', 0.0))}"
    )
    if connections:
        lines.append(
            f" 连接数:{connections.get('total', 0)} 个"
            f"（TCP {connections.get('tcp', 0)} / UDP {connections.get('udp', 0)}"
            f"；已建立 {connections.get('established', 0)}"
            f" / 监听 {connections.get('listen', 0)}"
            f" / TIME_WAIT {connections.get('time_wait', 0)}）"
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
    lines.append(f" Top {len(top)}（按{label}）:")
    for index, item in enumerate(top, start=1):
        cpu_part = f"{item.get('cpu_percent', 0.0):.1f}%"
        mem_part = f"{human_bytes(item.get('memory', 0))}（{item.get('memory_percent', 0.0):.1f}%）"
        lines.append(f"  {index}. {item.get('name', '?')}　CPU {cpu_part}　内存 {mem_part}")
    return lines


def build_detail_report(
    snapshot: dict[str, Any],
    *,
    top_n: int = 5,
    process_sort_key: str = "cpu",
    max_partitions: int = 8,
    disk_path: str = "/",
    sections: dict[str, bool] | None = None,
) -> str:
    """生成状态详情。"""
    sections = sections or {}
    blocks: list[list[str]] = [["主机状态", _TITLE_RULE]]

    if sections.get("system", True):
        blocks.append(_section_system(snapshot))
    if sections.get("resource", True):
        blocks.append(_section_resource(snapshot))
    if sections.get("disk", True):
        blocks.append(
            _section_disk(snapshot, max_partitions=max_partitions, disk_path=disk_path)
        )
    extended = _section_extended(snapshot)
    if extended:
        blocks.append(extended)
    if sections.get("network", True):
        blocks.append(_section_network(snapshot))
    if sections.get("process", True):
        blocks.append(_section_process(snapshot, top_n=top_n, sort_key=process_sort_key))

    errors = snapshot.get("errors") or []
    if errors and sections.get("errors", True):
        blocks.append(["【采集错误】", *[f" ！{item}" for item in errors[:5]]])

    return "\n".join("\n".join(block) for block in blocks if block)
