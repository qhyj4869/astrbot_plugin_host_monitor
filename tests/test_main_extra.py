from __future__ import annotations

import asyncio
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

PLUGIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_DIR.parent))

# 测试在宿主机 Python（未安装 AstrBot）上运行，main.py 顶层导入 astrbot.api，
# 这里注入最小 stub；与 test_host_monitor.py 中的 stub 保持一致。
if "astrbot" not in sys.modules:
    try:  # 已安装真实 AstrBot 时优先使用
        import astrbot.api  # noqa: F401
    except ImportError:
        _astrbot = types.ModuleType("astrbot")
        _api = types.ModuleType("astrbot.api")
        _api.logger = __import__("logging").getLogger("astrbot-test")
        _api.AstrBotConfig = dict
        _event = types.ModuleType("astrbot.api.event")

        class _AstrMessageEvent:  # 仅用于类型注解
            pass

        class _Filter:
            @staticmethod
            def command(_name, alias=None):  # noqa: ANN001 - 装饰器工厂
                def decorator(func):
                    return func

                return decorator

        _event.AstrMessageEvent = _AstrMessageEvent
        _event.filter = _Filter()
        _star = types.ModuleType("astrbot.api.star")

        class _Star:
            def __init__(self, context=None):
                self.context = context

            async def terminate(self):
                return None

        def _register(*_args, **_kwargs):
            def decorator(cls):
                return cls

            return decorator

        _star.Context = object
        _star.Star = _Star
        _star.register = _register
        _astrbot.api = _api
        sys.modules["astrbot"] = _astrbot
        sys.modules["astrbot.api"] = _api
        sys.modules["astrbot.api.event"] = _event
        sys.modules["astrbot.api.star"] = _star

# 插件部署时目录名就是包名；本地工作目录名不同（plugin_work）时挂一个同名的
# 别名包，让相对导入仍然可用，测试无需依赖部署后的目录结构。
_PKG_NAME = "astrbot_plugin_host_monitor"
if _PKG_NAME not in sys.modules and not (PLUGIN_DIR.parent / _PKG_NAME).is_dir():
    _alias = types.ModuleType(_PKG_NAME)
    _alias.__path__ = [str(PLUGIN_DIR)]
    sys.modules[_PKG_NAME] = _alias

from astrbot_plugin_host_monitor import main as main_module  # noqa: E402
from astrbot_plugin_host_monitor.main import (  # noqa: E402
    HostMonitorPlugin,
    _format_diagnostics,
    _unsupported_platform_message,
)


def _diagnostics_values(**overrides) -> dict:
    """构造 _format_diagnostics 的默认参数，便于各用例按需覆盖。"""
    values = {
        "version": "2.2.0",
        "render_mode": "image",
        "admin_only": True,
        "allowed_users": 2,
        "sample_interval": 0.5,
        "disk_path": "/",
        "network_rate_unit": "mib",
        "cache_ttl": 1.5,
        "top_n": 5,
        "max_partitions": 8,
        "sections": {
            "system": True,
            "resource": True,
            "disk": True,
            "container": True,
            "network": True,
            "process": False,
            "errors": True,
        },
        "renderer_closed": False,
        "renderer_error": None,
        "elapsed_ms": 42.5,
        "errors": [],
    }
    values.update(overrides)
    return values


class DiagnosticsFormatTests(unittest.TestCase):
    def test_contains_key_labels(self) -> None:
        text = _format_diagnostics(**_diagnostics_values())
        self.assertIsInstance(text, str)
        for expected in (
            "【服务状态插件诊断】",
            "插件版本：2.2.0",
            "输出方式：图片（image）",
            "仅管理员：是",
            "授权用户：2 人",
            "采样间隔：0.5 秒",
            "磁盘路径：/",
            "网络速率单位：MiB/s",
            "快照缓存：1.5 秒",
            "进程排行：5",
            "分区上限：8",
            "显示分区：系统 开",
            "容器 开",
            "进程 关",
            "渲染器：可用",
            "最近渲染错误：无",
            "本次采集：42.5 ms",
            "采集异常：无",
            "读取错误：无",
        ):
            self.assertIn(expected, text)

    def test_reports_errors_and_closed_renderer(self) -> None:
        text = _format_diagnostics(
            **_diagnostics_values(
                errors=["读取 CPU 信息失败"],
                renderer_closed=True,
                renderer_error="渲染器已关闭",
            )
        )
        self.assertIn("读取 CPU 信息失败", text)
        self.assertIn("渲染器：已关闭", text)
        self.assertIn("最近渲染错误：渲染器已关闭", text)

    def test_network_fields_in_diagnostics(self) -> None:
        text = _format_diagnostics(
            **_diagnostics_values(network_interface="eth0", include_virtual=True)
        )
        self.assertIn("统计网卡：eth0", text)
        self.assertIn("包含虚拟网卡：是", text)
        default_text = _format_diagnostics(**_diagnostics_values())
        self.assertIn("统计网卡：全部物理网卡", default_text)
        self.assertIn("包含虚拟网卡：否", default_text)

    def test_collection_failure_is_reported(self) -> None:
        text = _format_diagnostics(
            **_diagnostics_values(elapsed_ms=None, collect_error="OSError: boom")
        )
        self.assertIn("采集异常：OSError: boom", text)
        self.assertIn("本次采集：失败（OSError: boom）", text)


class PlatformGuardTests(unittest.TestCase):
    def test_windows_message(self) -> None:
        self.assertEqual(
            _unsupported_platform_message("Windows"),
            "本插件仅支持 Linux 系统（当前：Windows），无法读取服务状态。",
        )

    def test_linux_is_supported(self) -> None:
        self.assertEqual(_unsupported_platform_message("Linux"), "")

    def test_unknown_system_still_warns(self) -> None:
        self.assertIn("未知", _unsupported_platform_message(""))


class RenderConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    """渲染并发上限：名额被占时直接回退文本，且名额在所有路径上都会归还。"""

    @staticmethod
    def _plugin(render_mode: str = "image") -> HostMonitorPlugin:
        # 不跑 __init__（会建渲染器 / 读配置），只补本用例需要的属性
        plugin = object.__new__(HostMonitorPlugin)
        plugin.render_mode = render_mode
        plugin._render_sem = asyncio.Semaphore(main_module.RENDER_CONCURRENCY)
        plugin._renderer = SimpleNamespace(render=AsyncMock(return_value=("x.png", None)))
        plugin.top_n = 5
        plugin.process_sort_key = "cpu"
        plugin.max_partitions = 8
        plugin.disk_path = "/"
        plugin.sections = {}
        plugin.network_rate_unit = "mib"
        return plugin

    async def test_busy_semaphore_falls_back_without_rendering(self) -> None:
        plugin = self._plugin()
        await plugin._render_sem.acquire()  # 模拟已有请求正在渲染
        try:
            result = await plugin._render_image({}, "compact")
        finally:
            plugin._render_sem.release()
        self.assertIsNone(result)
        plugin._renderer.render.assert_not_awaited()

    async def test_text_mode_skips_semaphore_and_renderer(self) -> None:
        plugin = self._plugin("text")
        plugin._render_sem = None  # 文本模式不应访问信号量
        self.assertIsNone(await plugin._render_image({}, "detail"))
        plugin._renderer.render.assert_not_awaited()

    async def test_semaphore_released_and_kwargs_after_success(self) -> None:
        plugin = self._plugin()
        with patch.object(main_module, "build_compact_html", return_value="<html></html>"):
            self.assertEqual(await plugin._render_image({}, "compact"), "x.png")
        self.assertFalse(plugin._render_sem.locked())  # 成功后必须归还名额
        kwargs = plugin._renderer.render.await_args.kwargs
        self.assertEqual(kwargs["prefix"], "compact")
        self.assertIsNone(kwargs["max_height"])  # 紧凑图不裁剪

    async def test_detail_passes_renderer_height_cap(self) -> None:
        plugin = self._plugin()
        with patch.object(main_module, "build_detail_html", return_value="<html></html>"):
            self.assertEqual(await plugin._render_image({}, "detail"), "x.png")
        self.assertFalse(plugin._render_sem.locked())
        kwargs = plugin._renderer.render.await_args.kwargs
        self.assertEqual(kwargs["prefix"], "detail")
        self.assertEqual(kwargs["max_height"], main_module.MAX_IMAGE_HEIGHT)

    async def test_semaphore_released_when_render_raises(self) -> None:
        plugin = self._plugin()
        plugin._renderer.render = AsyncMock(side_effect=RuntimeError("browser down"))
        with patch.object(main_module, "build_detail_html", return_value="<html></html>"):
            self.assertIsNone(await plugin._render_image({}, "detail"))
        self.assertFalse(plugin._render_sem.locked())

    def test_browser_missing_notice_prepended(self) -> None:
        plugin = self._plugin()
        plugin._renderer.missing_browser = True
        text = plugin._with_fallback_notice("服务状态")
        self.assertTrue(text.startswith(main_module.BROWSER_MISSING_NOTICE + "\n"))
        plugin.render_mode = "text"
        self.assertEqual(plugin._with_fallback_notice("服务状态"), "服务状态")

    async def test_combined_mode_image_only_for_compact(self) -> None:
        plugin = self._plugin("combined")
        plugin._renderer.render = AsyncMock(return_value=("x.png", None))
        self.assertIsNone(await plugin._render_image({}, "detail"))
        plugin._renderer.render.assert_not_awaited()
        with patch.object(main_module, "build_compact_html", return_value="<html></html>"):
            self.assertEqual(await plugin._render_image({}, "compact"), "x.png")
        kwargs = plugin._renderer.render.await_args.kwargs
        self.assertEqual(kwargs["prefix"], "compact")
        self.assertEqual(kwargs["viewport_width"], main_module.COMPACT_VIEWPORT_WIDTH)
        self.assertIsNone(kwargs["max_height"])

    async def test_collect_timeout_propagates(self) -> None:
        plugin = self._plugin()
        plugin.sample_interval = 0.5
        plugin.disk_path = "/"
        plugin.network_interface = ""
        plugin.include_virtual = False
        async def slow(**_kwargs):
            await asyncio.sleep(5)
            return {}
        with (
            patch.object(main_module, "collect_snapshot", side_effect=slow),
            patch.object(main_module, "COLLECT_CALL_TIMEOUT", 0.01),
        ):
            with self.assertRaises(asyncio.TimeoutError):
                await plugin._snapshot(include_deep=False, process_mode="count")


class SettingsLogTests(unittest.TestCase):
    def test_config_log_only_when_changed(self) -> None:
        plugin = object.__new__(HostMonitorPlugin)
        plugin.config = {"render_mode": "text", "top_n": 4}
        with patch.object(main_module.logger, "info") as info:
            plugin._reload_settings()
            self.assertEqual(info.call_count, 1)
            plugin._reload_settings()  # 配置未变不重复刷 INFO
            self.assertEqual(info.call_count, 1)
            plugin.config = {"render_mode": "text", "top_n": 6}
            plugin._reload_settings()
            self.assertEqual(info.call_count, 2)


if __name__ == "__main__":
    unittest.main()
