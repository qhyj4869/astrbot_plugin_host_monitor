"""AstrBot 服务状态插件。

`/服务器状态` 输出概览，`/服务详情` 输出详情，`/服务诊断` 输出插件自检信息。
数据从本机 /proc、/sys 等路径读取，默认输出图片，失败时改为文本。
"""

from __future__ import annotations

import asyncio
import os
import platform
import re
import time
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

from .collector import IS_LINUX, collect_snapshot
from .renderer import (
    COMPACT_VIEWPORT_WIDTH,
    IMAGE_DIRNAME,
    MAX_IMAGE_HEIGHT,
    VIEWPORT_WIDTH,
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

RENDER_CALL_TIMEOUT = 90.0  # 单次图片渲染的整体超时（含浏览器启动），超时回退文本
COLLECT_CALL_TIMEOUT = 40.0  # 单次采集兜底超时；正常情况下 1~2 秒内完成
COMMAND_COOLDOWN = 5.0  # 同一发送者两条命令的最小请求间隔（秒），纯内存冷却，不进配置
RENDER_CONCURRENCY = 1  # 同时只跑一张图；渲染繁忙时后续请求直接回退文本
PLUGIN_VERSION_FALLBACK = "2.2.0"  # metadata.yaml 读不到时的兜底版本


def _read_plugin_version() -> str:
    """从 metadata.yaml 读取 version（极简正则解析，导入时不依赖 PyYAML）。

    metadata.yaml 是版本号的唯一来源；解析失败时退回兜底常量。
    """
    try:
        with open(os.path.join(PLUGIN_DIR, "metadata.yaml"), encoding="utf-8") as fh:
            for line in fh:
                match = re.match(r"\s*version\s*:\s*(\S+)", line)
                if match:
                    value = match.group(1).strip().strip("\"'")
                    if value:
                        # metadata 写作 v2.1.0，注册信息沿用历史的 2.1.0 形式
                        return value[1:] if value[:1] in ("v", "V") else value
    except OSError:
        pass
    return PLUGIN_VERSION_FALLBACK


PLUGIN_VERSION = _read_plugin_version()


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
# 平台提示与诊断文本（纯函数，便于单测）
# --------------------------------------------------------------------------- #
_SECTION_LABELS = {
    "system": "系统",
    "resource": "资源",
    "disk": "磁盘",
    "container": "容器",
    "network": "网络",
    "process": "进程",
    "errors": "错误",
}


# 图片模式不可用时，在文字报告顶部给出的提示
BROWSER_MISSING_NOTICE = "未检测到 chrome-headless-shell，自动转为文字模式发送"
_RENDER_MODE_LABELS = {
    "image": "图片",
    "combined": "概览图+详情文本",
    "text": "文本",
}


def _unsupported_platform_message(system: str) -> str:
    """非 Linux 平台返回提示文本，Linux 返回空字符串。

    采集逻辑只认 /proc、/sys，其他平台无法工作；这里只做提示，不抛异常。
    """
    if system == "Linux":
        return ""
    return (
        f"本插件仅支持 Linux 系统（当前：{system or '未知'}），"
        "无法读取服务状态。"
    )


def _format_diagnostics(
    *,
    version: str,
    render_mode: str,
    admin_only: bool,
    allowed_users: int,
    sample_interval: float,
    disk_path: str,
    network_rate_unit: str,
    cache_ttl: float,
    network_interface: str = "",
    include_virtual: bool = False,
    top_n: int,
    max_partitions: int,
    sections: dict[str, bool],
    renderer_closed: bool,
    renderer_error: str | None,
    elapsed_ms: float | None,
    errors: list[str] | tuple[str, ...],
    collect_error: str | None = None,
) -> str:
    """把诊断值拼成纯文本报告；本函数不读配置、不碰全局状态。"""
    mode_text = _RENDER_MODE_LABELS.get(render_mode, "文本")
    rate_text = "Mbps" if network_rate_unit == "mbps" else "MiB/s"
    section_text = " / ".join(
        f"{_SECTION_LABELS.get(key, key)} {'开' if enabled else '关'}"
        for key, enabled in sections.items()
    ) or "无"
    if collect_error:
        collect_text = f"失败（{collect_error}）"
    elif elapsed_ms is None:
        collect_text = "未执行"
    else:
        collect_text = f"{elapsed_ms:.1f} ms"
    error_text = "；".join(str(item) for item in errors) if errors else "无"
    lines = [
        "【服务状态插件诊断】",
        f"插件版本：{version}",
        f"输出方式：{mode_text}（{render_mode}）",
        f"仅管理员：{'是' if admin_only else '否'}",
        f"授权用户：{allowed_users} 人",
        f"采样间隔：{sample_interval:g} 秒",
        f"磁盘路径：{disk_path}",
        f"网络速率单位：{rate_text}",
        f"统计网卡：{network_interface or '全部物理网卡'}",
        f"包含虚拟网卡：{'是' if include_virtual else '否'}",
        f"快照缓存：{cache_ttl:g} 秒",
        f"进程排行：{top_n}",
        f"分区上限：{max_partitions}",
        f"显示分区：{section_text}",
        f"渲染器：{'已关闭' if renderer_closed else '可用'}",
        f"最近渲染错误：{renderer_error or '无'}",
        f"本次采集：{collect_text}",
        f"采集异常：{collect_error or '无'}",
        f"读取错误：{error_text}",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 插件
# --------------------------------------------------------------------------- #
@register(
    "astrbot_plugin_host_monitor",
    "local",
    "查看 Linux 服务状态",
    PLUGIN_VERSION,
)
class HostMonitorPlugin(Star):
    """服务状态插件。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config or {}
        self._reload_settings()
        self._renderer = ImageRenderer(os.path.join(DATA_DIR, IMAGE_DIRNAME))
        self._snapshot_lock = asyncio.Lock()
        self._snapshot_cache: dict[tuple[bool, str], tuple[float, dict[str, Any]]] = {}
        self._last_request: dict[str, float] = {}  # 发送者 -> 上次放行的时刻
        # 全局渲染并发上限：Chrome 同时只跑一张图，多出来的请求改用文本
        self._render_sem = asyncio.Semaphore(RENDER_CONCURRENCY)

        logger.info(
            f"服务状态插件 v{PLUGIN_VERSION} 已加载"
            f"（采样间隔 {self.sample_interval}s，磁盘 {self.disk_path}，"
            f"速率单位 {'Mbps' if self.network_rate_unit == 'mbps' else 'MiB/s'}，"
            f"输出 {_RENDER_MODE_LABELS.get(self.render_mode, '文本')}）"
        )

    # ------------------------------------------------------------------ #
    # 配置
    # ------------------------------------------------------------------ #
    def _reload_settings(self, *, log: bool = True) -> None:
        # AstrBot 在“保存后重载插件”时会重新实例化本类，因此本方法随
        # __init__ 再次执行；没有可靠的配置更新事件可订阅，这里显式打一条
        # 日志便于确认配置确实生效（README 的重载提示由文档侧另行加强）。
        # 另外各指令入口也会再调一次：WebUI 保存后配置对象通常是原地更新的，
        # 这样不重载插件也能让新配置生效；重复加载只在配置变化时打日志，
        # 避免每次命令都刷一条 INFO。
        cfg = self.config
        self.disk_path = str(cfg.get("disk_path") or "/")
        self.sample_interval = min(max(_safe_float(cfg.get("cpu_sample_interval", 0.5), 0.5), 0.1), 5.0)
        rate_unit = str(cfg.get("network_rate_unit", "MiB/s")).strip().lower()
        self.network_rate_unit = "mbps" if rate_unit in ("mbps", "mb", "mbps/s") else "mib"
        self.network_interface = str(cfg.get("network_interface") or "").strip()
        self.include_virtual = _safe_bool(cfg.get("include_virtual", False), False)
        self.top_n = min(max(_safe_int(cfg.get("top_n", 5), 5), 1), 10)
        self.max_partitions = min(max(_safe_int(cfg.get("max_partitions", 8), 8), 1), 64)
        sort_key = str(cfg.get("process_sort_key", "cpu")).strip().lower()
        self.process_sort_key = "memory" if sort_key == "memory" else "cpu"
        mode = str(cfg.get("render_mode", "image")).strip().lower()
        if mode in ("combined", "combo", "mixed", "概览图+详情文本", "概览图详情文本"):
            self.render_mode = "combined"
        elif mode in ("text", "文本", "纯文本"):
            self.render_mode = "text"
        else:
            self.render_mode = "image"

        self.sections = {
            "system": _safe_bool(cfg.get("show_system", True), True),
            "resource": _safe_bool(cfg.get("show_resource", True), True),
            "disk": _safe_bool(cfg.get("show_disk", True), True),
            "container": _safe_bool(cfg.get("show_container", True), True),
            "network": _safe_bool(cfg.get("show_network", True), True),
            "process": _safe_bool(cfg.get("show_process", True), True),
            "errors": _safe_bool(cfg.get("show_errors", True), True),
        }
        self.admin_only = _safe_bool(cfg.get("admin_only", True), True)
        allowed_users = cfg.get("allowed_users", [])
        if isinstance(allowed_users, str):
            allowed_users = [item.strip() for item in allowed_users.split(",") if item.strip()]
        self.allowed_users = {str(item).strip() for item in (allowed_users or []) if str(item).strip()}
        self.cache_ttl = min(max(_safe_float(cfg.get("snapshot_cache_ttl", 1.5), 1.5), 0.0), 30.0)
        signature = (
            self.render_mode,
            self.sample_interval,
            self.disk_path,
            self.network_rate_unit,
            self.network_interface,
            self.include_virtual,
            self.cache_ttl,
            self.admin_only,
            tuple(sorted(self.sections.items())),
            tuple(sorted(self.allowed_users)),
            self.top_n,
            self.max_partitions,
            self.process_sort_key,
        )
        previous = getattr(self, "_settings_signature", None)
        if previous is None or signature != previous:
            logger.info(
                f"服务状态：配置已（重）加载（输出 {_RENDER_MODE_LABELS.get(self.render_mode, '文本')}，"
                f"采样间隔 {self.sample_interval}s，磁盘 {self.disk_path}，"
                f"速率单位 {'Mbps' if self.network_rate_unit == 'mbps' else 'MiB/s'}，"
                f"快照缓存 {self.cache_ttl}s，仅管理员 {self.admin_only}）"
            )
        self._settings_signature = signature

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

    def _rate_limited(self, event: AstrMessageEvent) -> bool:
        """按发送者做简单冷却：COMMAND_COOLDOWN 秒内重复请求直接拒绝。

        采集侧已有快照缓存去重，这里进一步限制渲染开销（图片渲染最贵）。
        被拒绝的尝试不刷新计时，避免持续刷屏的人永远放行不了。
        """
        sender = str(event.get_sender_id() or "").strip() or "_unknown_"
        now = time.monotonic()
        last = self._last_request.get(sender)
        if last is not None and now - last < COMMAND_COOLDOWN:
            return True
        if len(self._last_request) > 1024:  # 长期运行后防止字典无限增长
            cutoff = now - COMMAND_COOLDOWN
            self._last_request = {
                key: stamp
                for key, stamp in self._last_request.items()
                if stamp > cutoff
            }
        self._last_request[sender] = now
        return False

    # ------------------------------------------------------------------ #
    # 采集与渲染
    # ------------------------------------------------------------------ #
    async def _snapshot(
        self, *, include_deep: bool, process_mode: str
    ) -> dict[str, Any]:
        return await asyncio.wait_for(
            collect_snapshot(
                interval=self.sample_interval,
                disk_path=self.disk_path,
                interface=getattr(self, "network_interface", ""),
                include_virtual_interfaces=getattr(self, "include_virtual", False),
                top_n=self.top_n,
                process_sort_key=self.process_sort_key,
                process_mode=process_mode,
                include_deep=include_deep,
            ),
            timeout=COLLECT_CALL_TIMEOUT,
        )

    async def _get_snapshot(
        self, *, include_deep: bool, process_mode: str
    ) -> dict[str, Any]:
        """串行采集并复用短时快照，避免并发扫描 /proc。"""
        key = (
            include_deep,
            process_mode,
            getattr(self, "network_interface", ""),
            getattr(self, "include_virtual", False),
        )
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
            network_rate_unit=self.network_rate_unit,
        )

    async def _render_image(self, snapshot: dict[str, Any], kind: str) -> str | None:
        """按需把报告渲染成图片；该类型未开启图片或渲染失败时返回 None（调用方回退文本）。"""
        mode = getattr(self, "render_mode", "image")
        if kind == "detail":
            use_image = mode == "image"
        else:
            use_image = mode in ("image", "combined")
        if not use_image:
            return None
        # 已有渲染占着名额时立刻回退文本，不排队等 Chromium；
        # 文本模式在上一行就返回，完全不碰信号量。
        if self._render_sem.locked():
            logger.info("服务状态：图片渲染正忙，%s 先回退纯文本", kind)
            return None
        try:
            # async with 保证超时 / 异常 / 取消等所有路径都能释放信号量
            async with self._render_sem:
                if kind == "compact":
                    html_text = build_compact_html(
                        snapshot,
                        network_rate_unit=self.network_rate_unit,
                        width=COMPACT_VIEWPORT_WIDTH,
                    )
                else:
                    html_text = build_detail_html(
                        snapshot,
                        top_n=self.top_n,
                        process_sort_key=self.process_sort_key,
                        max_partitions=self.max_partitions,
                        disk_path=self.disk_path,
                        sections=self.sections,
                        network_rate_unit=self.network_rate_unit,
                    )
                # 详情图限制最大高度，紧凑图保持整页截图
                max_height = MAX_IMAGE_HEIGHT if kind != "compact" else None
                viewport_width = (
                    COMPACT_VIEWPORT_WIDTH if kind == "compact" else VIEWPORT_WIDTH
                )
                # 调用方整体超时兜底：防止信号量被渲染长时间占住
                path, render_error = await asyncio.wait_for(
                    self._renderer.render(
                        html_text,
                        prefix=kind,
                        max_height=max_height,
                        viewport_width=viewport_width,
                    ),
                    timeout=RENDER_CALL_TIMEOUT,
                )
        except TimeoutError:
            logger.warning(
                f"服务状态：{kind} 图片渲染超时（>{RENDER_CALL_TIMEOUT:.0f}s），回退纯文本"
            )
            return None
        except Exception as exc:  # noqa: BLE001 - 渲染异常一律回退文本
            logger.warning(f"服务状态：{kind} 图片渲染异常，回退纯文本: {exc}")
            return None
        if not path:
            # 错误取自 render() 持锁期间算好的返回值，不用 last_error（有竞态）
            logger.warning(
                f"服务状态：{kind} 图片渲染失败，回退纯文本（{render_error}）"
            )
        return path

    def _with_fallback_notice(self, text: str) -> str:
        """图片模式因缺少浏览器而回退时，在报告顶部加一行提示。"""
        if self.render_mode in ("image", "combined") and getattr(
            self._renderer, "missing_browser", False
        ):
            return f"{BROWSER_MISSING_NOTICE}\n{text}"
        return text

    def _prepare_request(self, event: AstrMessageEvent, kind: str) -> str | None:
        """命令公共前置检查；返回应直接回复的提示，None 表示放行。"""
        if not self._allowed(event):
            return "无权查看服务状态。"
        self._reload_settings()  # WebUI 保存的配置即时生效
        unsupported = _unsupported_platform_message(platform.system())
        if unsupported:
            return unsupported
        if self._rate_limited(event):
            return "请求太频繁，请稍后再试。"
        if not self.admin_only:  # 开放模式下留一条审计日志
            logger.info("服务状态：用户 %s 查询了 %s", event.get_sender_id(), kind)
        return None

    def _prune_text_mode_images(self) -> None:
        """文本模式下也定期清理旧图片，避免图片模式残留的 PNG 永不清理。"""
        try:
            self._renderer.prune_if_due()
        except Exception as exc:  # noqa: BLE001 - 清理失败不影响命令
            logger.debug("服务状态：清理旧图片失败: %s", exc)

    # ------------------------------------------------------------------ #
    # 指令：紧凑状态报告
    # ------------------------------------------------------------------ #
    @filter.command("服务器状态", alias={"服务状态", "serverstatus"})
    async def host_status(self, event: AstrMessageEvent):
        """查看服务器状态。"""
        denied = self._prepare_request(event, "概览")
        if denied:
            yield event.plain_result(denied)
            return
        if self.render_mode != "image":
            self._prune_text_mode_images()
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
        try:
            text = build_compact_report(
                snapshot, network_rate_unit=self.network_rate_unit
            )
        except Exception:  # noqa: BLE001 - 文本回退也不能把命令弄崩
            logger.error("生成纯文本状态报告失败", exc_info=True)
            text = "生成状态报告失败，请查看 AstrBot 日志。"
        yield event.plain_result(self._with_fallback_notice(text))

    # ------------------------------------------------------------------ #
    # 指令：状态详情
    # ------------------------------------------------------------------ #
    @filter.command("服务详情", alias={"主机详情", "详细状态", "hostdetail"})
    async def host_detail(self, event: AstrMessageEvent):
        """查看服务器详情。"""
        denied = self._prepare_request(event, "详情")
        if denied:
            yield event.plain_result(denied)
            return
        if self.render_mode != "image":
            self._prune_text_mode_images()
        try:
            snapshot = await self._get_snapshot(include_deep=True, process_mode="details")
        except Exception as exc:  # noqa: BLE001
            logger.error(f"采集服务详情失败: {exc}", exc_info=True)
            yield event.plain_result("读取服务详情失败，请查看 AstrBot 日志。")
            return
        image_path = await self._render_image(snapshot, "detail")
        if image_path:
            yield event.image_result(image_path)
            return
        try:
            text = self._render_detail(snapshot)
        except Exception:  # noqa: BLE001 - 文本回退也不能把命令弄崩
            logger.error("生成纯文本详情报告失败", exc_info=True)
            text = "生成状态详情失败，请查看 AstrBot 日志。"
        yield event.plain_result(self._with_fallback_notice(text))

    # ------------------------------------------------------------------ #
    # 指令：插件诊断（仅管理员，不计入限流）
    # ------------------------------------------------------------------ #
    @filter.command("服务诊断", alias={"主机诊断", "hostdiag"})
    async def host_diagnostics(self, event: AstrMessageEvent):
        """输出配置、渲染器状态和一次真实采集的耗时，便于排查问题。"""
        if not self._allowed(event):
            yield event.plain_result("无权查看服务状态。")
            return
        self._reload_settings()  # 诊断应当反映当前生效的配置
        unsupported = _unsupported_platform_message(platform.system())
        if unsupported:
            yield event.plain_result(unsupported)
            return
        if not self.admin_only:  # 开放模式下留一条审计日志
            logger.info("服务状态：用户 %s 查询了 %s", event.get_sender_id(), "诊断")
        elapsed_ms: float | None = None
        errors: list[str] = []
        collect_error: str | None = None
        try:
            # 诊断要真实耗时，这里绕过快照缓存直接采集一次
            started = time.perf_counter()
            snapshot = await self._snapshot(include_deep=True, process_mode="details")
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            errors = list(snapshot.get("errors") or [])
        except Exception as exc:  # noqa: BLE001 - 采集失败也要把诊断结果发出去
            collect_error = f"{type(exc).__name__}: {exc}"
            logger.error("服务诊断：采集失败: %s", exc, exc_info=True)
        text = _format_diagnostics(
            version=PLUGIN_VERSION,
            render_mode=self.render_mode,
            admin_only=self.admin_only,
            allowed_users=len(self.allowed_users),
            sample_interval=self.sample_interval,
            disk_path=self.disk_path,
            network_rate_unit=self.network_rate_unit,
            network_interface=getattr(self, "network_interface", ""),
            include_virtual=getattr(self, "include_virtual", False),
            cache_ttl=self.cache_ttl,
            top_n=self.top_n,
            max_partitions=self.max_partitions,
            sections=self.sections,
            renderer_closed=bool(getattr(self._renderer, "_closed", False)),
            renderer_error=getattr(self._renderer, "last_error", None),
            elapsed_ms=elapsed_ms,
            errors=errors,
            collect_error=collect_error,
        )
        yield event.plain_result(text)

    async def terminate(self) -> None:
        """插件卸载 / 停用时释放浏览器。"""
        try:
            await self._renderer.close()
        except Exception as exc:  # noqa: BLE001 - 释放失败不应阻塞卸载
            logger.warning(f"服务状态：释放图片渲染器失败: {exc}")
        await super().terminate()
