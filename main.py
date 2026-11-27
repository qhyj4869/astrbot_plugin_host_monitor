"""AstrBot 主机状态插件。

`/服务器状态` 输出概览，`/主机详情` 输出详情。
数据从本机 /proc、/sys 等路径读取，默认输出图片，失败时改为文本。
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

from .collector import collect_snapshot
from .renderer import (
    IMAGE_DIRNAME,
    ImageRenderer,
    build_compact_html,
    build_detail_html,
)
from .textreports import (
    build_compact_report,
    build_detail_report,
)

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(PLUGIN_DIR, "data")


# --------------------------------------------------------------------------- #
# 配置解析小工具
# --------------------------------------------------------------------------- #
def _safe_int(value: Any, fallback: int) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return fallback


def _safe_float(value: Any, fallback: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return fallback


def _safe_bool(value: Any, fallback: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    if value is None:
        return fallback
    return bool(value)


# --------------------------------------------------------------------------- #
# 插件
# --------------------------------------------------------------------------- #
@register(
    "astrbot_plugin_host_monitor",
    "local",
    "查看 Linux 主机状态",
    "2.1.0",
)
class HostMonitorPlugin(Star):
    """主机状态插件。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config or {}
        self._reload_settings()
        self._renderer = ImageRenderer(os.path.join(DATA_DIR, IMAGE_DIRNAME))
        self._snapshot_lock = asyncio.Lock()
        self._snapshot_cache: dict[tuple[bool, str], tuple[float, dict[str, Any]]] = {}

        logger.info(
            "主机状态插件 v2.1.0 已加载"
            f"（采样间隔 {self.sample_interval}s，磁盘 {self.disk_path}，"
            f"网卡 {self.network_interface or '全部物理网卡'}，"
            f"输出 {'图片' if self.render_mode == 'image' else '文本'}）"
        )

    # ------------------------------------------------------------------ #
    # 配置
    # ------------------------------------------------------------------ #
    def _reload_settings(self) -> None:
        cfg = self.config
        self.disk_path = str(cfg.get("disk_path") or "/")
        self.network_interface = str(cfg.get("network_interface") or "").strip()
        self.sample_interval = min(max(_safe_float(cfg.get("cpu_sample_interval", 0.5), 0.5), 0.1), 5.0)
        self.include_virtual = _safe_bool(cfg.get("include_virtual_interfaces", False), False)
        self.top_n = min(max(_safe_int(cfg.get("top_n", 5), 5), 1), 30)
        self.max_partitions = min(max(_safe_int(cfg.get("max_partitions", 8), 8), 1), 64)
        sort_key = str(cfg.get("process_sort_key", "cpu")).strip().lower()
        self.process_sort_key = "memory" if sort_key == "memory" else "cpu"
        mode = str(cfg.get("render_mode", "image")).strip().lower()
        self.render_mode = "text" if mode in ("text", "文本", "纯文本") else "image"

        self.sections = {
            "system": _safe_bool(cfg.get("show_system", True), True),
            "resource": _safe_bool(cfg.get("show_resource", True), True),
            "disk": _safe_bool(cfg.get("show_disk", True), True),
            "network": _safe_bool(cfg.get("show_network", True), True),
            "process": _safe_bool(cfg.get("show_process", True), True),
            "errors": _safe_bool(cfg.get("show_errors", True), True),
        }
        self.admin_only = _safe_bool(cfg.get("admin_only", True), True)
        allowed_users = cfg.get("allowed_users", [])
        if isinstance(allowed_users, str):
            allowed_users = [item.strip() for item in allowed_users.split(",") if item.strip()]
        self.allowed_users = {str(item).strip() for item in (allowed_users or []) if str(item).strip()}
        self.extended_metrics = _safe_bool(cfg.get("extended_metrics", False), False)
        self.cache_ttl = min(max(_safe_float(cfg.get("snapshot_cache_ttl", 1.5), 1.5), 0.0), 30.0)
        if self.network_interface and not os.path.exists(
            os.path.join("/sys/class/net", self.network_interface)
        ):
            logger.warning(
                "主机状态：配置的网卡 %s 不存在，网络速率将显示为 0",
                self.network_interface,
            )

    def _allowed(self, event: AstrMessageEvent) -> bool:
        """管理员、白名单用户或开放模式决定是否可以采集主机信息。"""
        sender_id = str(event.get_sender_id() or "").strip()
        if sender_id and sender_id in self.allowed_users:
            return True
        if not self.admin_only:
            return True
        try:
            return bool(event.is_admin())
        except Exception:  # noqa: BLE001 - 权限异常时按拒绝处理
            return False

    # ------------------------------------------------------------------ #
    # 采集与渲染
    # ------------------------------------------------------------------ #
    async def _snapshot(
        self, *, include_deep: bool, process_mode: str
    ) -> dict[str, Any]:
        return await collect_snapshot(
            interval=self.sample_interval,
            disk_path=self.disk_path,
            interface=self.network_interface,
            top_n=self.top_n,
            process_sort_key=self.process_sort_key,
            process_mode=process_mode,
            include_deep=include_deep,
            extended_metrics=self.extended_metrics,
            include_virtual_interfaces=self.include_virtual,
        )

    async def _get_snapshot(
        self, *, include_deep: bool, process_mode: str
    ) -> dict[str, Any]:
        """串行采集并复用短时快照，避免并发扫描 /proc。"""
        key = (include_deep, process_mode)
        loop = asyncio.get_running_loop()
        async with self._snapshot_lock:
            cached = self._snapshot_cache.get(key)
            if cached and loop.time() - cached[0] <= self.cache_ttl:
                return cached[1]
            snapshot = await self._snapshot(
                include_deep=include_deep, process_mode=process_mode
            )
            self._snapshot_cache[key] = (loop.time(), snapshot)
            return snapshot

    def _render_detail(self, snapshot: dict[str, Any]) -> str:
        return build_detail_report(
            snapshot,
            top_n=self.top_n,
            process_sort_key=self.process_sort_key,
            max_partitions=self.max_partitions,
            disk_path=self.disk_path,
            sections=self.sections,
        )

    async def _render_image(self, snapshot: dict[str, Any], kind: str) -> str | None:
        """按需把报告渲染成图片；未开启图片模式或渲染失败时返回 None（调用方回退文本）。"""
        if self.render_mode != "image":
            return None
        try:
            if kind == "compact":
                html_text = build_compact_html(snapshot)
            else:
                html_text = build_detail_html(
                    snapshot,
                    top_n=self.top_n,
                    process_sort_key=self.process_sort_key,
                    max_partitions=self.max_partitions,
                    disk_path=self.disk_path,
                    sections=self.sections,
                )
            path = await self._renderer.render(html_text, prefix=kind)
        except Exception as exc:  # noqa: BLE001 - 渲染异常一律回退文本
            logger.warning(f"主机状态：{kind} 图片渲染异常，回退纯文本: {exc}")
            return None
        if not path:
            logger.warning(
                f"主机状态：{kind} 图片渲染失败，回退纯文本（{self._renderer.last_error}）"
            )
        return path

    # ------------------------------------------------------------------ #
    # 指令：紧凑状态报告
    # ------------------------------------------------------------------ #
    @filter.command("服务器状态", alias={"主机状态", "serverstatus"})
    async def host_status(self, event: AstrMessageEvent):
        """查看服务器状态。"""
        if not self._allowed(event):
            yield event.plain_result("无权查看主机状态。")
            return
        try:
            snapshot = await self._get_snapshot(include_deep=False, process_mode="count")
        except Exception as exc:  # noqa: BLE001 - 兜底，避免采集异常导致插件不可用
            logger.error(f"采集服务器状态失败: {exc}", exc_info=True)
            yield event.plain_result("读取服务器状态失败，请查看 AstrBot 日志。")
            return
        image_path = await self._render_image(snapshot, "compact")
        if image_path:
            yield event.image_result(image_path)
            return
        yield event.plain_result(build_compact_report(snapshot))

    # ------------------------------------------------------------------ #
    # 指令：状态详情
    # ------------------------------------------------------------------ #
    @filter.command("主机详情", alias={"详细状态", "hostdetail"})
    async def host_detail(self, event: AstrMessageEvent):
        """查看服务器详情。"""
        if not self._allowed(event):
            yield event.plain_result("无权查看主机状态。")
            return
        try:
            snapshot = await self._get_snapshot(include_deep=True, process_mode="details")
        except Exception as exc:  # noqa: BLE001
            logger.error(f"采集主机详情失败: {exc}", exc_info=True)
            yield event.plain_result("读取主机详情失败，请查看 AstrBot 日志。")
            return
        image_path = await self._render_image(snapshot, "detail")
        if image_path:
            yield event.image_result(image_path)
            return
        yield event.plain_result(self._render_detail(snapshot))

    async def terminate(self) -> None:
        """插件卸载 / 停用时释放浏览器。"""
        try:
            await self._renderer.close()
        except Exception as exc:  # noqa: BLE001 - 释放失败不应阻塞卸载
            logger.warning(f"主机状态：释放图片渲染器失败: {exc}")
        await super().terminate()
