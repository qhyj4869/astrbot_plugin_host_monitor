"""服务状态图片渲染（Playwright + Chromium）。

`render_mode=image` 时使用。渲染失败返回 (None, 错误信息)，由调用方改为发送文本。
"""

from __future__ import annotations

import asyncio
import html
import os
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
from .textreports import DEFAULT_PARTITION_MOUNTS, DEVELOPER_LINE, os_version, storage_totals

TITLE = "服务状态"
IMAGE_DIRNAME = "images"
KEEP_IMAGES = 40  # 最多保留多少张渲染出的卡片图
MAX_IMAGE_AGE = 24 * 3600  # 超过一天的图片会被清理
LAUNCH_TIMEOUT = 30.0  # 首次启动浏览器（含下载/解压）的等待上限
RENDER_TIMEOUT = 25.0  # 单张图片的渲染上限
VIEWPORT_WIDTH = 760
# 概览图主要在手机上查看：视口收窄到 560，缩放后字号仍清晰
COMPACT_VIEWPORT_WIDTH = 560
DEVICE_SCALE = 2  # 2 倍图，手机上不糊
# 详情页可能很长（分区、进程、容器信息一多就会很高）。整页截图在手机上
# 需要不停上下滑动，所以把图片高度裁到 2400 CSS 像素以内，保证一张图
# 大致能在一两屏内看完；超出部分由裁剪舍弃（不缩放，避免文字变糊）。
MAX_IMAGE_HEIGHT = 2400

# 浏览器启动参数：容器 / root 环境下的常规组合
LAUNCH_ARGS = [
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-extensions",
    "--hide-scrollbars",
]
SAFE_LAUNCH_ARGS = [
    arg for arg in LAUNCH_ARGS if arg not in ("--no-sandbox", "--disable-setuid-sandbox")
]
IDLE_TIMEOUT = 5 * 60  # 浏览器空闲 5 分钟后自动关闭
LAUNCH_RETRY_COOLDOWN = 60.0  # 启动失败后的重试冷却时间
# playwright 没装自带浏览器时，退而求其次找系统 Chromium
FALLBACK_BROWSERS = (
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/google-chrome",
)

# 只清理本插件自己生成的图片（见 `_new_path`）：
# 文件名格式为 {前缀}-{YYYYmmdd-HHMMSS}-{毫秒后三位}.png，前缀来自 render(prefix=)。
# 目录里其他来源的 .png 一律不动。
_IMAGE_NAME_RE = re.compile(r"^(?:compact|detail|status)-\d{8}-\d{6}-\d{3}\.png$")

_FONT_STACK = (
    '-apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", '
    '"Noto Sans CJK SC", "WenQuanYi Zen Hei", "Microsoft YaHei", sans-serif'
)

_CSS = """
* { margin: 0; padding: 0; box-sizing: border-box; }
body {
  width: __WIDTH__px;
  background: #eef1f5;
  font-family: __FONT__;
  color: #1f2328;
  padding: 18px;
}
.card {
  background: #ffffff;
  border: 1px solid #e2e6ec;
  border-radius: 18px;
  padding: 22px 24px 20px;
}
.head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 16px;
  padding-bottom: 14px;
  border-bottom: 1px solid #e2e6ec;
}
.head h1 { font-size: 25px; font-weight: 600; letter-spacing: 2px; }
.head .time { font-size: 13px; color: #6b7280; white-space: nowrap; }
.tiles {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
  margin: 18px 0 4px;
}
.tile {
  background: #f6f8fb;
  border: 1px solid #e6eaef;
  border-radius: 14px;
  padding: 14px 16px 13px;
}
.tile .name { font-size: 14px; color: #5b6472; letter-spacing: 1px; }
.tile .val { font-size: 30px; font-weight: 600; line-height: 1.25; }
.tile .val.small { font-size: 21px; color: #4b5563; }
.tile .sub { font-size: 13px; color: #6b7280; }
.bar {
  height: 8px;
  margin-top: 9px;
  background: #e4e8ee;
  border-radius: 6px;
  overflow: hidden;
}
.bar i { display: block; height: 100%; border-radius: 6px; }
.rows { margin-top: 16px; }
.row {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 18px;
  padding: 9px 2px;
  border-bottom: 1px dashed #e6eaef;
  font-size: 15px;
}
.row:last-child { border-bottom: none; }
.row .k { color: #5b6472; white-space: nowrap; }
.row .v { text-align: right; overflow-wrap: anywhere; }
.block { margin-top: 18px; }
.block h2 {
  font-size: 15px;
  font-weight: 600;
  color: #0b62c4;
  letter-spacing: 1px;
  padding: 6px 10px;
  background: #f6f8fb;
  border-left: 3px solid #0b62c4;
  border-radius: 4px;
}
.block .rows { margin-top: 6px; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
.foot {
  margin-top: 18px;
  padding-top: 12px;
  border-top: 1px solid #e2e6ec;
  text-align: center;
  font-size: 12px;
  color: #8b93a1;
  letter-spacing: 1px;
}
"""
_CSS_TEMPLATE = _CSS
_CSS = _CSS.replace("__WIDTH__", str(VIEWPORT_WIDTH)).replace("__FONT__", _FONT_STACK)


def _css_for(width: int) -> str:
    return _CSS_TEMPLATE.replace("__WIDTH__", str(width)).replace("__FONT__", _FONT_STACK)


# --------------------------------------------------------------------------- #
# 图片高度裁剪
# --------------------------------------------------------------------------- #
def clip_height(
    content_height: float, max_height: float = MAX_IMAGE_HEIGHT
) -> float | None:
    """内容高度超过上限时返回裁剪高度，否则返回 None（表示用整页截图）。"""
    # 高度非法（测量失败 / 空页面）时同样回退整页截图，交给浏览器决定。
    if content_height <= 0 or max_height <= 0:
        return None
    if content_height <= max_height:
        return None
    return float(max_height)


# --------------------------------------------------------------------------- #
# HTML 片段
# --------------------------------------------------------------------------- #
def _esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _tone(percent: float) -> str:
    """按占用率给进度条配色。"""
    if percent >= 85:
        return "#cf222e"
    if percent >= 65:
        return "#9a6700"
    return "#1a7f37"


def _bar(percent: float) -> str:
    ratio = max(0.0, min(100.0, float(percent)))
    return (
        '<div class="bar"><i style="width:%.1f%%;background:%s"></i></div>'
        % (ratio, _tone(ratio))
    )


def _tile(label: str, percent: float | None, sub: str) -> str:
    """指标磁贴：大号百分比 + 进度条 + 一行小字。percent 为 None 时只显示文字。"""
    if percent is None:
        head = f'<div class="val small">{_esc(sub)}</div>'
        tail = ""
    else:
        head = f'<div class="val" style="color:{_tone(percent)}">{percent:.0f}%</div>'
        tail = _bar(percent) + f'<div class="sub">{_esc(sub)}</div>'
    return (
        f'<div class="tile"><div class="name">{_esc(label)}</div>{head}{tail}</div>'
    )


def _row(label: str, value: Any, mono: bool = False) -> str:
    cls = "v mono" if mono else "v"
    return (
        f'<div class="row"><span class="k">{_esc(label)}</span>'
        f'<span class="{cls}">{_esc(value)}</span></div>'
    )


def _block(title: str, rows: list[str]) -> str:
    return f'<div class="block"><h2>{_esc(title)}</h2>{"".join(rows)}</div>'


def _page(title: str, stamp: str, body: str, width: int = VIEWPORT_WIDTH) -> str:
    return (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
        f"<style>{_css_for(width)}</style></head><body><div class=\"card\">"
        f'<div class="head"><h1>{_esc(title)}</h1>'
        f'<span class="time">{_esc(stamp)}</span></div>'
        f"{body}<div class=\"foot\">{_esc(DEVELOPER_LINE)}</div>"
        "</div></body></html>"
    )


def _pair(used: float, total: float) -> str:
    return f"{human_bytes(used)}/{human_bytes(total)}"


def _cpu_core_text(cpu: dict[str, Any]) -> str:
    freq = f" / {cpu['mhz'] / 1000:.2f}GHz" if cpu.get("mhz") else ""
    if cpu.get("physical_cores") and cpu["physical_cores"] != cpu.get("logical_cores"):
        text = f"{cpu['physical_cores']} 物理核 / {cpu['logical_cores']} 线程{freq}"
    else:
        text = f"{cpu.get('logical_cores', 0)} 核心{freq}"
    if cpu.get("quota_cores"):
        text += f"（配额 {cpu['quota_cores']:g} 核）"
    return text


def _quota_cores_text(cpu: dict[str, Any]) -> str:
    if cpu.get("quota_cores"):
        return f"{cpu.get('logical_cores', 0)} 核心（配额 {cpu['quota_cores']:g} 核）"
    return f"{cpu.get('logical_cores', 0)} 核心"


def _virtualization_text(host: dict[str, Any]) -> str:
    """虚拟架构只输出平台名称；未检测到虚拟化时按物理机展示。"""
    return host.get("virtualization") or "物理机"


def _clock(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts if ts else time.time()))


# --------------------------------------------------------------------------- #
# 1. 状态概览卡片（/服务器状态）
# --------------------------------------------------------------------------- #
def build_compact_html(
    snapshot: dict[str, Any],
    *,
    network_rate_unit: str = "mib",
    width: int = COMPACT_VIEWPORT_WIDTH,
) -> str:
    cpu = snapshot.get("cpu") or {}
    host = snapshot.get("host") or {}
    load = snapshot.get("load") or {}
    memory = snapshot.get("memory") or {}
    swap = snapshot.get("swap") or {}
    network = snapshot.get("network") or {}
    processes = snapshot.get("processes") or {}
    connections = snapshot.get("connections") or {}

    storage_percent, storage_used, storage_avail, storage_total = storage_totals(snapshot)

    tiles = "".join(
        [
            _tile(
                "CPU利用",
                cpu.get("usage", 0.0),
                _quota_cores_text(cpu),
            ),
            _tile(
                "运行内存",
                memory.get("percent", 0.0),
                _pair(memory.get("used", 0), memory.get("total", 0)),
            ),
            _tile(
                "虚拟内存",
                swap.get("percent", 0.0) if swap.get("total") else None,
                _pair(swap.get("used", 0), swap.get("total", 0))
                if swap.get("total")
                else "未启用",
            ),
            _tile(
                "存储空间",
                storage_percent if storage_total else None,
                f"{human_bytes(storage_used)}/{human_bytes(storage_avail)}/"
                f"{human_bytes(storage_total)}"
                if storage_total
                else "读取失败",
            ),
        ]
    )

    rows = "".join(
        [
            _row("系统版本", os_version(snapshot)),
            _row("内核版本", host.get("kernel") or "未知"),
            _row(
                "运行负载",
                "{percent:.0f}% ({l1:.2f}，{l5:.2f}，{l15:.2f})".format(
                    percent=load.get("percent", 0.0),
                    l1=load.get("load1", 0.0),
                    l5=load.get("load5", 0.0),
                    l15=load.get("load15", 0.0),
                ),
            ),
            _row("CPU型号", cpu.get("model") or "未知处理器", mono=True),
            _row(
                "网络流量",
                f"上传 {human_bytes(network.get('sent', 0))}　"
                f"下载 {human_bytes(network.get('received', 0))}",
            ),
            _row(
                "网络速率",
                f"上传 {format_network_rate(network.get('upload_rate', 0.0), network_rate_unit)}　"
                f"下载 {format_network_rate(network.get('download_rate', 0.0), network_rate_unit)}",
            ),
            _row("运行进程", f"{processes.get('processes', 0)}个"),
            _row("网络连接", f"{connections.get('total', 0)}个"),
            _row("运行环境", (snapshot.get("scope") or {}).get("label", "未知")),
            _row("当前时间", _clock()),
            _row("开机时长", format_uptime_dhms(snapshot.get("uptime", 0.0))),
        ]
    )

    body = f'<div class="tiles">{tiles}</div><div class="rows">{rows}</div>'
    return _page(TITLE, _clock(), body, width=width)


# --------------------------------------------------------------------------- #
# 2. 状态详情卡片（/主机详情）
# --------------------------------------------------------------------------- #
def _system_rows(snapshot: dict[str, Any]) -> list[str]:
    host = snapshot.get("host") or {}
    cpu = snapshot.get("cpu") or {}
    boot_time = snapshot.get("boot_time") or 0
    boot_text = _clock(boot_time) if boot_time else "未知"

    rows = [
        _row("运行环境", (snapshot.get("scope") or {}).get("label", "未知")),
        _row("系统版本", host.get("os") or "未知"),
        _row(
            "内核版本",
            f"{host.get('kernel') or '未知'}（{host.get('arch') or '未知架构'}）",
        ),
        _row(
            "CPU型号",
            f"{cpu.get('model') or '未知处理器'} · {_cpu_core_text(cpu)}",
            mono=True,
        ),
        _row("虚拟架构", _virtualization_text(host)),
    ]
    rows.append(_row("运行时间", format_duration(snapshot.get("uptime", 0.0))))
    rows.append(_row("启动时间", boot_text))
    rows.append(_row("系统时间", _clock()))
    return rows


def _resource_tiles(snapshot: dict[str, Any]) -> str:
    cpu = snapshot.get("cpu") or {}
    memory = snapshot.get("memory") or {}
    swap = snapshot.get("swap") or {}
    mem_total = memory.get("total", 0)

    mem_sub = _pair(memory.get("used", 0), mem_total)
    if mem_total:
        mem_sub += f"（可用 {human_bytes(memory.get('available', 0))}）"
    return "".join(
        [
            _tile("CPU利用", cpu.get("usage", 0.0), _quota_cores_text(cpu)),
            _tile("运行内存", memory.get("percent", 0.0), mem_sub),
            _tile(
                "虚拟内存",
                swap.get("percent", 0.0) if swap.get("total") else None,
                _pair(swap.get("used", 0), swap.get("total", 0))
                if swap.get("total")
                else "未启用",
            ),
        ]
    )


def _disk_rows(
    snapshot: dict[str, Any], mounts: tuple[str, ...], max_partitions: int = 8
) -> list[str]:
    partitions = [
        item
        for item in (snapshot.get("partitions") or [])
        if item.get("mountpoint") in mounts
    ]
    disk_io = snapshot.get("disk_io") or {}
    if not partitions:
        return [_row("分区", "未检测到可用分区")]

    rows = []
    for item in partitions[:max_partitions]:
        fstype = item.get("fstype") or "-"
        rows.append(
            _row(
                f"{item['device']} → 被挂载到 {item['mountpoint']}（{fstype}）",
                f"{item['percent']:.0f}%　{human_bytes(item['used'])}/"
                f"{human_bytes(item['total'])}",
            )
        )
        rows.append(
            '<div class="row" style="padding-top:0;border-bottom:1px dashed #e6eaef">'
            f'<span class="k">{_esc(item.get("mountpoint") or "-")}</span>'
            f'<span style="flex:1;margin:0 12px">{_bar(item["percent"])}</span></div>'
        )
    if len(partitions) > max_partitions:
        rows.append(_row("未展示分区", f"{len(partitions) - max_partitions} 个"))
    rows.append(
        _row(
            "磁盘 IO",
            f"读取 {human_rate(disk_io.get('read_rate', 0.0))}　"
            f"写入 {human_rate(disk_io.get('write_rate', 0.0))}　"
            f"（累计 读取 {human_bytes(disk_io.get('total_read', 0))} / "
            f"写入 {human_bytes(disk_io.get('total_write', 0))}）",
        )
    )
    return rows


def _network_rows(
    snapshot: dict[str, Any], network_rate_unit: str = "mib"
) -> list[str]:
    network = snapshot.get("network") or {}
    connections = snapshot.get("connections") or {}
    rows = [
        _row(
            "累计流量",
            f"上传 {human_bytes(network.get('sent', 0))}　"
            f"下载 {human_bytes(network.get('received', 0))}",
        ),
        _row(
            "当前速率",
            f"上传 {format_network_rate(network.get('upload_rate', 0.0), network_rate_unit)}　"
            f"下载 {format_network_rate(network.get('download_rate', 0.0), network_rate_unit)}",
        ),
    ]
    if connections:
        rows.append(
            _row(
                "连接数量",
                f"{connections.get('total', 0)} 个（TCP {connections.get('tcp', 0)}"
                f" / UDP {connections.get('udp', 0)}；已经建立 "
                f"{connections.get('established', 0)} / 正在监听 "
                f"{connections.get('listen', 0)} / 时间等待 "
                f"{connections.get('time_wait', 0)}）",
            )
        )
    return rows


def _container_rows(snapshot: dict[str, Any]) -> list[str]:
    """容器数量与 Docker 虚拟网络；插件自身在容器内时输出不存在值。"""
    containers = snapshot.get("containers")
    if not containers:
        return [_row("容器数量", "未知"), _row("虚拟网桥", "未知")]
    if containers.get("in_container"):
        return [_row("容器数量", "不存在值"), _row("虚拟网桥", "不存在值")]
    total_text = (
        f"{containers.get('total', 0)}个"
        if containers.get("available")
        else "未检测到 Docker"
    )
    rows = [
        _row("容器数量", total_text),
        _row("虚拟网桥", f"{containers.get('networks', 0)}个"),
    ]
    abnormal = [
        f"{item.get('name', '?')}({item.get('state') or '未知'})"
        for item in (containers.get("items") or [])
        if str(item.get("state") or "").lower() != "running"
    ]
    if abnormal:
        rows.append(_row("异常容器", "、".join(abnormal[:6])))
    return rows


def _process_rows(
    snapshot: dict[str, Any], top_n: int, sort_key: str
) -> list[str]:
    processes = snapshot.get("processes") or {}
    top = processes.get("top") or []
    label = "内存" if sort_key == "memory" else "CPU"

    rows = [
        _row(
            "进程 / 线程",
            f"{processes.get('processes', 0)} 个 / {processes.get('threads', 0)} 个",
        ),
        _row("排序", f"Top {min(top_n, len(top))}（按{label}）"),
    ]
    for index, item in enumerate(top[:top_n], start=1):
        rows.append(
            _row(
                f"{index}. {item.get('name', '?')}",
                f"CPU {item.get('cpu_percent', 0.0):.1f}%　"
                f"RAM {human_bytes(item.get('memory', 0))}"
                f"（{item.get('memory_percent', 0.0):.1f}%）",
                mono=True,
            )
        )
    return rows


def build_detail_html(
    snapshot: dict[str, Any],
    *,
    top_n: int = 5,
    process_sort_key: str = "cpu",
    max_partitions: int = 8,
    disk_path: str = "/",
    sections: dict[str, bool] | None = None,
    network_rate_unit: str = "mib",
    width: int = VIEWPORT_WIDTH,
) -> str:
    sections = sections or {}
    blocks: list[str] = []

    if sections.get("system", True):
        blocks.append(_block("【系统信息】", _system_rows(snapshot)))
    if sections.get("resource", True):
        cpu = snapshot.get("cpu") or {}
        load = snapshot.get("load") or {}
        rows = [
            _row(
                "系统负载",
                "{percent:.0f}% ({l1:.2f} / {l5:.2f} / {l15:.2f})".format(
                    percent=load.get("percent", 0.0),
                    l1=load.get("load1", 0.0),
                    l5=load.get("load5", 0.0),
                    l15=load.get("load15", 0.0),
                ),
            )
        ]
        per_core = cpu.get("per_core") or []
        if per_core:
            shown = " ".join(f"{value:.0f}%" for value in per_core[:8])
            if len(per_core) > 8:
                shown += f" …共{len(per_core)}核"
            rows.append(_row("各核心值", shown))
        blocks.append(
            f'<div class="block"><h2>【资源概览】</h2>'
            f'<div class="tiles" style="margin-top:12px">'
            f"{_resource_tiles(snapshot)}</div>"
            f'<div class="rows">{"".join(rows)}</div></div>'
        )
    if sections.get("disk", True):
        mounts = tuple(dict.fromkeys((disk_path, *DEFAULT_PARTITION_MOUNTS)))
        rows = _disk_rows(
            snapshot, mounts=mounts, max_partitions=max(1, max_partitions)
        )
        blocks.append(_block("【磁盘分区】", rows))
    if sections.get("container", True):
        blocks.append(_block("【容器信息】", _container_rows(snapshot)))
    if sections.get("network", True):
        blocks.append(
            _block("【网络统计】", _network_rows(snapshot, network_rate_unit))
        )
    if sections.get("process", True):
        blocks.append(
            _block("【进程信息】", _process_rows(snapshot, top_n, process_sort_key))
        )

    errors = snapshot.get("errors") or []
    if errors and sections.get("errors", True):
        blocks.append(
            _block("【采集错误】", [_row("异常项", item) for item in errors[:5]])
        )

    return _page(TITLE, _clock(), "".join(blocks), width=width)


# --------------------------------------------------------------------------- #
# 3. 渲染器：复用同一个 Chromium 实例
# --------------------------------------------------------------------------- #
class ImageRenderer:
    """懒启动、复用单个 Chromium 的图片渲染器。

    * `render()` 返回 ``(路径, 错误信息)``；失败时路径为 None，错误在锁内算好。
    * 渲染串行执行（一把锁），避免并发起多个页面把内存打满。
    * `close()` 之后本实例不再可用（幂等，可重复调用）。
    """

    def __init__(self, out_dir: str):
        self.out_dir = out_dir
        self.last_error: str | None = None
        self.missing_browser = False  # Playwright / chrome-headless-shell 未安装
        self._playwright = None
        self._browser = None
        self._lock = asyncio.Lock()
        self._launch_failed = False
        self._retry_after = 0.0
        self._last_used = 0.0
        self._idle_task: asyncio.Task | None = None
        self._closed = False  # close() 置位后，任何 render() 都立即失败
        self._last_prune = float("-inf")  # 上次清理图片的 monotonic 时刻；-inf 表示尚未清理

    # ---------------------------------------------------------------- 内部
    def _browser_available(self) -> bool:
        if self._browser is None:
            return False
        try:
            return bool(self._browser.is_connected())
        except Exception:  # noqa: BLE001
            return False

    async def _close_browser(self) -> None:
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:  # noqa: BLE001
                pass
        self._browser = None

    def _schedule_idle_close(self) -> None:
        if self._closed:
            return
        if self._idle_task is not None and not self._idle_task.done():
            self._idle_task.cancel()
        self._idle_task = asyncio.create_task(self._idle_close_loop())

    async def _idle_close_loop(self) -> None:
        try:
            while self._browser_available() and not self._closed:
                # 每轮按“距上次使用还剩多久”计算休眠时间：最后一次使用后
                # 约 IDLE_TIMEOUT 就真正关闭，而不是每轮都睡满导致拖到 5-10 分钟。
                remaining = IDLE_TIMEOUT - (time.monotonic() - self._last_used)
                await asyncio.sleep(max(0.5, remaining))
                async with self._lock:
                    if not self._browser_available() or self._closed:
                        return
                    if time.monotonic() - self._last_used >= IDLE_TIMEOUT:
                        await self._close_browser()
                        await self._shutdown_playwright()
                        return
        except asyncio.CancelledError:
            pass

    async def _ensure_browser(self):
        """在锁内调用；返回可用的 Browser，崩溃后允许自动重建。"""
        if self._closed:
            raise RuntimeError("渲染器已关闭")
        if self._browser_available():
            return self._browser
        await self._close_browser()
        if self._launch_failed and time.monotonic() < self._retry_after:
            raise RuntimeError(self.last_error or "浏览器不可用")
        self._launch_failed = False

        try:
            from playwright.async_api import async_playwright
        except Exception as exc:  # noqa: BLE001 - 未安装 playwright
            self._launch_failed = True
            self.missing_browser = True
            self._retry_after = time.monotonic() + LAUNCH_RETRY_COOLDOWN
            raise RuntimeError(f"未安装 playwright（{type(exc).__name__}: {exc}）") from exc

        try:
            self._playwright = await async_playwright().start()
            first_exc: Exception | None = None
            executables = (None, *(path for path in FALLBACK_BROWSERS if os.path.exists(path)))
            for executable in executables:
                for args in (SAFE_LAUNCH_ARGS, LAUNCH_ARGS):
                    try:
                        kwargs = {"headless": True, "args": args}
                        if executable:
                            kwargs["executable_path"] = executable
                        self._browser = await self._playwright.chromium.launch(**kwargs)
                        self.missing_browser = False
                        self._last_used = time.monotonic()
                        self._schedule_idle_close()
                        return self._browser
                    except Exception as exc:  # noqa: BLE001 - 尝试下一组启动参数
                        first_exc = exc
                        await self._close_browser()

            self._launch_failed = True
            self._retry_after = time.monotonic() + LAUNCH_RETRY_COOLDOWN
            # 没有可用的 Chromium / chrome-headless-shell 时给调用方一个明确信号，
            # 用于在文字报告顶部提示“已自动转为文字模式”。
            error_text = str(first_exc).lower()
            if any(
                marker in error_text
                for marker in ("executable", "chrome-headless-shell", "chromium")
            ):
                self.missing_browser = True
            raise RuntimeError(f"启动 Chromium 失败（{first_exc}）") from first_exc
        finally:
            # 整个启动过程都在这个 try 里：失败、超时被 wait_for 取消、或被
            # 外部取消时，都尽力回收半启动的浏览器 / playwright，
            # 避免 Chromium 变成孤儿进程（否则最长可空闲存活约 10 分钟）。
            if not self._browser_available():
                await self._close_browser()
                await self._shutdown_playwright()

    async def _shutdown_playwright(self) -> None:
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:  # noqa: BLE001
                pass
            self._playwright = None

    def _new_path(self, prefix: str) -> str:
        os.makedirs(self.out_dir, exist_ok=True)
        return os.path.join(
            self.out_dir,
            f"{prefix}-{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}.png",
        )

    def _prune(self) -> None:
        """删除过期图片，并限制总张数（只清理本插件生成的文件）。"""
        self._last_prune = time.monotonic()
        try:
            files = [
                os.path.join(self.out_dir, name)
                for name in os.listdir(self.out_dir)
                if _IMAGE_NAME_RE.match(name)
            ]
        except OSError:
            return
        now = time.time()
        keep: list[str] = []
        for path in sorted(files, key=lambda p: os.path.getmtime(p), reverse=True):
            try:
                expired = now - os.path.getmtime(path) > MAX_IMAGE_AGE
            except OSError:
                continue
            if expired or len(keep) >= KEEP_IMAGES:
                try:
                    os.remove(path)
                except OSError:
                    pass
            else:
                keep.append(path)

    def prune_if_due(self, interval: float = 3600.0) -> None:
        """按间隔兜底清理旧图片；文本模式下也常驻清理，避免旧 PNG 堆积。"""
        if time.monotonic() - self._last_prune < interval:
            return
        self._prune()

    # ---------------------------------------------------------------- 对外
    async def render(
        self,
        html_text: str,
        *,
        prefix: str = "status",
        max_height: float | None = None,
        viewport_width: int = VIEWPORT_WIDTH,
    ) -> tuple[str | None, str | None]:
        """把 HTML 渲染成 PNG。

        返回 ``(路径, 错误信息)``：成功为 ``(路径, None)``，失败为 ``(None, 错误)``。
        错误在持锁期间计算并返回，调用方应使用返回值；`last_error` 仅为
        向后兼容继续维护。

        传入 ``max_height`` 时，若内容高度超过该值则只截取顶部一段
        （``clip``），避免详情页生成过长的图片；未传或高度未超限时保持
        整页截图。
        """
        if self._closed:
            self.last_error = "渲染器已关闭"
            return None, self.last_error
        async with self._lock:
            if self._closed:
                self.last_error = "渲染器已关闭"
                return None, self.last_error
            self.last_error = None

            try:
                browser = await asyncio.wait_for(
                    self._ensure_browser(), timeout=LAUNCH_TIMEOUT
                )
            except asyncio.TimeoutError:
                # wait_for 超时会取消启动协程；_ensure_browser 的 finally 已做
                # 一轮回收，这里再尽力兜底一次（两者都幂等）。
                self._launch_failed = True
                self._retry_after = time.monotonic() + LAUNCH_RETRY_COOLDOWN
                await self._close_browser()
                await self._shutdown_playwright()
                self.last_error = f"启动浏览器超时（>{LAUNCH_TIMEOUT:.0f}s）"
                return None, self.last_error
            except Exception as exc:  # noqa: BLE001
                # 注意：CancelledError 不在此列；启动期间被取消的回收
                # 由 _ensure_browser 的 finally 负责。
                self.last_error = str(exc)
                return None, self.last_error

            self._last_used = time.monotonic()
            context = None
            try:
                context = await browser.new_context(
                    viewport={"width": viewport_width, "height": 600},
                    device_scale_factor=DEVICE_SCALE,
                )
                page = await context.new_page()
                page.set_default_timeout(RENDER_TIMEOUT * 1000)
                await asyncio.wait_for(
                    page.set_content(html_text, wait_until="load"),
                    timeout=RENDER_TIMEOUT,
                )
                # 量一下整页内容高度：量失败（页面异常/被导航）就当作未知，
                # 回退到整页截图，不影响本次渲染结果。
                content_height: float | None
                try:
                    content_height = float(
                        await page.evaluate("document.documentElement.scrollHeight")
                    )
                except Exception:  # noqa: BLE001 - 量高失败不影响截图
                    content_height = None
                limit = (
                    clip_height(content_height, max_height)
                    if max_height and content_height is not None
                    else None
                )
                path = self._new_path(prefix)
                if limit is not None:
                    # 页面可能比默认视口窄，裁剪宽度取二者较小值，避免右边留白。
                    viewport = page.viewport_size or {}
                    clip_width = min(
                        viewport_width, viewport.get("width") or viewport_width
                    )
                    await asyncio.wait_for(
                        page.screenshot(
                            path=path,
                            full_page=False,
                            clip={
                                "x": 0,
                                "y": 0,
                                "width": clip_width,
                                "height": limit,
                            },
                        ),
                        timeout=RENDER_TIMEOUT,
                    )
                else:
                    await asyncio.wait_for(
                        page.screenshot(path=path, full_page=True),
                        timeout=RENDER_TIMEOUT,
                    )
                # 文件清理放到线程池，避免同步 listdir/remove 卡住事件循环
                await asyncio.to_thread(self._prune)
                return path, None
            except Exception as exc:  # noqa: BLE001 - 渲染失败交由调用方回退
                self.last_error = f"{type(exc).__name__}: {exc}"
                if not self._browser_available():
                    await self._close_browser()
                    await self._shutdown_playwright()
                return None, self.last_error
            finally:
                if context is not None:
                    try:
                        await context.close()
                    except Exception:  # noqa: BLE001
                        pass

    async def close(self) -> None:
        """插件卸载 / 重载时释放浏览器。可安全重复调用。"""
        # 先置位：正在等锁的 render() / _ensure_browser() 会立刻失败，
        # 不会再拉起新的 Chromium。
        self._closed = True
        task = self._idle_task
        self._idle_task = None
        if task is not None:
            task.cancel()
            try:
                await asyncio.wait((task,))
            except Exception:  # noqa: BLE001 - 等待失败不应阻塞卸载
                pass
        async with self._lock:
            await self._close_browser()
            await self._shutdown_playwright()
