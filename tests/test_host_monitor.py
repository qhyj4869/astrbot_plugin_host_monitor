from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

PLUGIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_DIR.parent))

# 测试在宿主机 Python（未安装 AstrBot，AstrBot 跑在容器里）上运行，
# main.py 顶层导入 astrbot.api，这里注入最小 stub 让单测无需 AstrBot。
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

from astrbot_plugin_host_monitor import collector, renderer, textreports  # noqa: E402
from astrbot_plugin_host_monitor.main import HostMonitorPlugin  # noqa: E402


def sample_snapshot() -> dict:
    return {
        "scope": {"mode": "host", "label": "宿主机"},
        "host": {
            "os": "Ubuntu 24.04.5 LTS",
            "kernel": "6.8.0-test",
            "arch": "x86_64",
            "virtualization": "KVM",
        },
        "cpu": {
            "model": "Test CPU",
            "logical_cores": 2,
            "physical_cores": 2,
            "mhz": 3000,
            "usage": 12.0,
            "per_core": [10.0, 14.0],
        },
        "load": {"load1": 0.5, "load5": 0.4, "load15": 0.3, "percent": 25.0},
        "memory": {
            "total": 1000,
            "used": 400,
            "available": 600,
            "cached": 100,
            "percent": 40.0,
        },
        "swap": {"total": 0, "used": 0, "free": 0, "percent": 0.0},
        "partitions": [
            {
                "device": "/dev/sda1",
                "mountpoint": "/",
                "fstype": "ext4",
                "percent": 30.0,
                "total": 1000,
                "used": 300,
                "avail": 700,
            },
            {
                "device": "/dev/sdb1",
                "mountpoint": "/data",
                "fstype": "ext4",
                "percent": 50.0,
                "total": 2000,
                "used": 1000,
                "avail": 1000,
            },
            {
                "device": "/dev/sdc1",
                "mountpoint": "/www",
                "fstype": "ext4",
                "percent": 60.0,
                "total": 3000,
                "used": 1800,
                "avail": 1200,
            },
        ],
        "disk_io": {"total_read": 100, "total_write": 200, "read_rate": 1, "write_rate": 2},
        "network": {
            "sent": 100,
            "received": 200,
            "upload_rate": 1,
            "download_rate": 2,
            "interfaces": [],
        },
        "connections": {
            "total": 99,
            "tcp": 80,
            "udp": 19,
            "established": 70,
            "listen": 7,
            "time_wait": 3,
        },
        "processes": {"processes": 42, "threads": 100, "top": []},
        "uptime": 3600,
        "boot_time": 1000,
        "containers": {
            "in_container": False,
            "available": True,
            "total": 5,
            "running": 3,
            "stopped": 2,
            "networks": 4,
        },
        "errors": [],
    }


class ReportTests(unittest.TestCase):
    def test_compact_uses_total_connections_and_scope(self) -> None:
        report = textreports.build_compact_report(sample_snapshot())
        self.assertTrue(report.startswith("服务状态\n"))
        self.assertIn("网络连接:99个", report)
        self.assertNotIn("网络连接:7个", report)
        self.assertIn("网络速率:上传", report)
        self.assertIn("运行环境:宿主机", report)
        self.assertIn("全栈开发:轻侯雨筠", report)

    def test_compact_renamed_fields(self) -> None:
        report = textreports.build_compact_report(sample_snapshot())
        self.assertIn("CPU利用:12% 2核心", report)
        self.assertIn("虚拟内存:", report)
        self.assertIn("网络流量:上传 100B　下载 200B", report)
        self.assertNotIn("数据范围", report)

    def test_compact_grouped_with_blank_lines(self) -> None:
        report = textreports.build_compact_report(sample_snapshot())
        lines = report.splitlines()
        self.assertIn("", lines)  # 有分组空行
        self.assertIn("运行负载:25% (0.50 / 0.40 / 0.30)", report)
        # 系统信息后空行、网络信息后空行
        self.assertNotIn("运行负载:25% (0.50，0.40，0.30)", report)
        self.assertEqual(lines.count(""), 3)

    def test_detail_quota_and_per_core_merged_in_one_paren(self) -> None:
        snapshot = sample_snapshot()
        snapshot["cpu"]["quota_cores"] = 1.5
        report = textreports.build_detail_report(snapshot)
        self.assertIn(
            "CPU利用:12% (配额 1.5 核 / 宿主机 2 核，各核心 10% 14%)", report
        )

    def test_detail_includes_configured_disk_path(self) -> None:
        report = textreports.build_detail_report(sample_snapshot(), disk_path="/www")
        self.assertIn("/dev/sdc1 → 被挂载到 /www", report)

    def test_detail_shows_container_info(self) -> None:
        report = textreports.build_detail_report(sample_snapshot())
        self.assertIn("【容器信息】", report)
        self.assertIn("容器数量:5个", report)
        self.assertIn("虚拟网桥:4个", report)
        self.assertIn("虚拟架构:KVM", report)
        self.assertNotIn("【扩展指标】", report)

    def test_detail_lists_abnormal_containers(self) -> None:
        snapshot = sample_snapshot()
        snapshot["containers"]["items"] = [
            {"name": "AstrBot-KTZ", "state": "running", "image": "img"},
            {"name": "LLBot-ZJS", "state": "exited", "image": "img"},
        ]
        report = textreports.build_detail_report(snapshot)
        self.assertIn("异常容器:LLBot-ZJS(exited)", report)
        self.assertNotIn("AstrBot-KTZ(running)", report)
        html_report = renderer.build_detail_html(snapshot)
        self.assertIn("异常容器", html_report)
        self.assertIn("LLBot-ZJS(exited)", html_report)

    def test_detail_shows_quota_cores(self) -> None:
        snapshot = sample_snapshot()
        snapshot["cpu"]["quota_cores"] = 1.5
        report = textreports.build_detail_report(snapshot)
        self.assertIn("配额 1.5 核 / 宿主机 2 核", report)
        html_report = renderer.build_detail_html(snapshot)
        self.assertIn("配额 1.5 核", html_report)

    def test_compact_shows_quota_cores_in_image(self) -> None:
        snapshot = sample_snapshot()
        snapshot["cpu"]["quota_cores"] = 1.0
        html_report = renderer.build_compact_html(snapshot)
        self.assertIn("配额 1 核", html_report)

    def test_detail_container_env_hides_counts(self) -> None:
        snapshot = sample_snapshot()
        snapshot["containers"] = {
            "in_container": True,
            "available": False,
            "total": 0,
            "running": 0,
            "stopped": 0,
            "networks": 0,
        }
        report = textreports.build_detail_report(snapshot)
        self.assertIn("容器数量:不存在值", report)
        self.assertIn("虚拟网桥:不存在值", report)

    def test_image_report_escapes_process_name(self) -> None:
        snapshot = sample_snapshot()
        snapshot["processes"]["top"] = [
            {
                "name": "<script>alert(1)</script>",
                "cpu_percent": 1.0,
                "memory": 1024,
                "memory_percent": 0.1,
            }
        ]
        html = renderer.build_detail_html(snapshot)
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_compact_time_uses_collected_at(self) -> None:
        snapshot = sample_snapshot()
        snapshot["collected_at"] = 1_700_000_000  # 固定时间戳，避免受缓存/渲染时刻影响
        report = textreports.build_compact_report(snapshot)
        expected = time.strftime(
            "%Y-%m-%d %H:%M:%S", time.localtime(1_700_000_000)
        )
        self.assertIn(f"当前时间:{expected}", report)


class CollectorTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def static_snapshot() -> dict:
        return {
            "host": {"virtualization": "KVM"},
            "scope": {"mode": "host", "label": "宿主机"},
            "cpu_static": {"model": "Test CPU", "logical_cores": 2, "physical_cores": 2},
            "memory": {"memory": {"total": 1000}, "swap": {"total": 0}},
            "load": {"load1": 0.5, "load5": 0.4, "load15": 0.3},
            "uptime": (3600.0, 1000.0),
            "partitions": [],
            "connections": {},
            "interfaces": [],
            "containers": None,
        }

    def test_process_name_sanitizes_control_characters(self) -> None:
        self.assertEqual(collector.sanitize_process_name("bad\nname\tvalue"), "bad?name?value")

    def test_count_processes_only_counts_numeric_entries(self) -> None:
        entries = [SimpleNamespace(name=name) for name in ("1", "2", "self", "thread-self")]

        class Scanned:
            def __enter__(self):
                return entries

            def __exit__(self, *_):
                return False

        with patch.object(collector.os, "scandir", return_value=Scanned()):
            self.assertEqual(collector.count_processes(), 2)

    def test_dynamic_probe_isolates_metric_failures(self) -> None:
        with (
            patch.object(collector, "read_cpu_times", side_effect=OSError("cpu failed")),
            patch.object(collector, "read_net_counters", return_value=(10, 20)),
            patch.object(collector, "read_disk_io", return_value=(30, 40)),
        ):
            result = collector._probe_dynamic("", False, False)
        self.assertEqual(result["cpu_times"], [])
        self.assertEqual(result["net"], (10, 20))
        self.assertEqual(result["disk_io"], (30, 40))
        self.assertTrue(result["errors"])

    async def test_count_mode_does_not_scan_process_table(self) -> None:
        probes = [
            {
                "cpu_times": [[0, 100]],
                "net": (0, 0),
                "disk_io": (0, 0),
                "processes": {},
                "sampled_at": 1.0,
                "process_sampled_at": 1.0,
                "errors": [],
            },
            {
                "cpu_times": [[50, 200]],
                "net": (100, 200),
                "disk_io": (100, 200),
                "processes": {},
                "sampled_at": 1.2,
                "process_sampled_at": 1.2,
                "errors": [],
            },
        ]
        with (
            patch.object(collector, "_collect_static", return_value=self.static_snapshot()),
            patch.object(collector, "_probe_dynamic", side_effect=probes) as probe,
            patch.object(collector, "count_processes", return_value=42),
            patch.object(collector.asyncio, "sleep", new=AsyncMock()),
        ):
            snapshot = await collector.collect_snapshot(interval=0.1, process_mode="count")
        self.assertEqual([call.args[2] for call in probe.call_args_list], [False, False])
        self.assertEqual(snapshot["processes"]["processes"], 42)
        self.assertAlmostEqual(snapshot["interval"], 0.2)

    async def test_process_cpu_uses_process_sample_interval(self) -> None:
        before_process = {
            1: {"name": "worker", "ticks": 10, "rss": 1024, "threads": 1, "uid": 0}
        }
        after_process = {
            1: {"name": "worker", "ticks": 30, "rss": 1024, "threads": 1, "uid": 0}
        }
        probes = [
            {
                "cpu_times": [[0, 100]],
                "net": (0, 0),
                "disk_io": (0, 0),
                "processes": before_process,
                "sampled_at": 1.0,
                "process_sampled_at": 1.1,
                "errors": [],
            },
            {
                "cpu_times": [[50, 200]],
                "net": (0, 0),
                "disk_io": (0, 0),
                "processes": after_process,
                "sampled_at": 1.2,
                "process_sampled_at": 1.4,
                "errors": [],
            },
        ]
        with (
            patch.object(collector, "_collect_static", return_value=self.static_snapshot()),
            patch.object(collector, "_probe_dynamic", side_effect=probes),
            patch.object(collector, "CLK_TCK", 100),
            patch.object(collector.asyncio, "sleep", new=AsyncMock()),
        ):
            snapshot = await collector.collect_snapshot(interval=0.1, process_mode="details")
        self.assertAlmostEqual(snapshot["processes"]["top"][0]["cpu_percent"], 66.7, places=1)


class PermissionTests(unittest.TestCase):
    def test_admin_whitelist_and_open_mode(self) -> None:
        plugin = SimpleNamespace(admin_only=True, allowed_users={"123"})
        admin = SimpleNamespace(get_sender_id=lambda: "999", is_admin=lambda: True)
        whitelist = SimpleNamespace(get_sender_id=lambda: "123", is_admin=lambda: False)
        guest = SimpleNamespace(get_sender_id=lambda: "456", is_admin=lambda: False)
        self.assertTrue(HostMonitorPlugin._allowed(plugin, admin))
        self.assertTrue(HostMonitorPlugin._allowed(plugin, whitelist))
        self.assertFalse(HostMonitorPlugin._allowed(plugin, guest))
        plugin.admin_only = False
        self.assertTrue(HostMonitorPlugin._allowed(plugin, guest))


class ConfigTests(unittest.TestCase):
    def test_schema_contains_new_security_and_performance_options(self) -> None:
        with (PLUGIN_DIR / "_conf_schema.json").open(encoding="utf-8-sig") as handle:
            schema = json.load(handle)
        for key in ("admin_only", "allowed_users", "network_rate_unit", "snapshot_cache_ttl"):
            self.assertIn(key, schema)
        self.assertNotIn("extended_metrics", schema)
        self.assertIn("show_container", schema)
        self.assertIn("network_interface", schema)
        self.assertIn("include_virtual", schema)

    def test_version_single_sourced_from_metadata(self) -> None:
        from astrbot_plugin_host_monitor.main import PLUGIN_VERSION

        metadata = (PLUGIN_DIR / "metadata.yaml").read_text(encoding="utf-8")
        match = re.search(r"^\s*version\s*:\s*(\S+)", metadata, re.MULTILINE)
        self.assertIsNotNone(match)
        self.assertEqual(PLUGIN_VERSION, match.group(1).strip("\"'").lstrip("vV"))


class PartitionTests(unittest.TestCase):
    """网络文件系统不调 statvfs；同文件系统的 disk_path 不重复统计。"""

    @staticmethod
    def _mounts(*lines: str) -> str:
        return "\n".join(lines) + "\n"

    def test_network_fs_reported_without_statvfs(self) -> None:
        mounts = self._mounts(
            "server:/share /mnt/nfs nfs4 rw,relatime 0 0",
            "fuse.sshfs /mnt/ssh fuse.sshfs rw 0 0",
            "/dev/sda1 / ext4 rw,relatime 0 0",
        )
        with (
            patch.object(collector, "read_text", return_value=mounts),
            patch.object(
                collector, "statvfs_usage", return_value=(10.0, 100, 50, 50)
            ) as statvfs,
        ):
            partitions = collector.collect_partitions("/")
        by_mount = {item["mountpoint"]: item for item in partitions}
        self.assertIn("/mnt/nfs", by_mount)
        self.assertEqual(by_mount["/mnt/nfs"]["total"], 0)
        self.assertEqual(by_mount["/mnt/nfs"]["fstype"], "nfs4")
        self.assertIn("/mnt/ssh", by_mount)
        # statvfs 只允许为本地文件系统调用
        self.assertEqual([call.args[0] for call in statvfs.call_args_list], ["/"])

    def test_disk_path_on_same_filesystem_not_duplicated(self) -> None:
        mounts = self._mounts("/dev/sda1 / ext4 rw,relatime 0 0")
        with (
            patch.object(collector, "read_text", return_value=mounts),
            patch.object(collector, "statvfs_usage", return_value=(10.0, 100, 50, 50)),
            patch.object(
                collector.os, "stat", return_value=SimpleNamespace(st_dev=42)
            ),
        ):
            partitions = collector.collect_partitions("/var")
        mountpoints = [item["mountpoint"] for item in partitions]
        self.assertEqual(mountpoints.count("/"), 1)
        self.assertNotIn("/var", mountpoints)

    def test_disk_path_on_other_filesystem_appended(self) -> None:
        mounts = self._mounts("/dev/sda1 / ext4 rw,relatime 0 0")
        stat_results = [SimpleNamespace(st_dev=1), SimpleNamespace(st_dev=2)]
        with (
            patch.object(collector, "read_text", return_value=mounts),
            patch.object(collector, "statvfs_usage", return_value=(10.0, 100, 50, 50)),
            patch.object(collector.os, "stat", side_effect=stat_results),
        ):
            partitions = collector.collect_partitions("/data")
        mountpoints = [item["mountpoint"] for item in partitions]
        self.assertIn("/", mountpoints)
        self.assertIn("/data", mountpoints)

    def test_decode_mount_field_octal_escapes(self) -> None:
        self.assertEqual(
            collector.decode_mount_field("/mnt/a\\040b\\011c\\012d\\134e"),
            "/mnt/a b\tc\nd\\e",
        )

    def test_sanitize_field_strips_control_characters(self) -> None:
        self.assertEqual(collector.sanitize_field("bad\nname\tvalue"), "bad?name?value")

    def test_compute_cpu_usage_handles_core_count_change(self) -> None:
        before = [[0, 100], [0, 100], [0, 100]]  # cpu + 2 核
        after = [[50, 200], [50, 200]]  # cpu + 1 核（热插拔）
        total, per_core = collector.compute_cpu_usage(before, after)
        self.assertEqual(len(per_core), 1)
        self.assertAlmostEqual(total, 50.0)


class RendererTests(unittest.IsolatedAsyncioTestCase):
    async def test_render_after_close_fails_fast(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            image_renderer = renderer.ImageRenderer(tmp)
            await image_renderer.close()
            path, error = await image_renderer.render("<html></html>", prefix="compact")
        self.assertIsNone(path)
        self.assertIn("已关闭", error or "")

    async def test_close_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            image_renderer = renderer.ImageRenderer(tmp)
            await image_renderer.close()
            await image_renderer.close()  # 不应抛异常

    def test_prune_only_removes_plugin_images(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            foreign = Path(tmp) / "someone-else.png"
            foreign.write_bytes(b"x")
            expired = Path(tmp) / "compact-20200101-000000-000.png"
            expired.write_bytes(b"x")
            old = time.time() - 2 * 24 * 3600
            os.utime(expired, (old, old))
            image_renderer = renderer.ImageRenderer(tmp)
            image_renderer._prune()
            self.assertTrue(foreign.exists())
            self.assertFalse(expired.exists())

    def test_prune_if_due_respects_interval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            expired = Path(tmp) / "compact-20200101-000000-000.png"
            expired.write_bytes(b"x")
            old = time.time() - 2 * 24 * 3600
            os.utime(expired, (old, old))
            image_renderer = renderer.ImageRenderer(tmp)
            # 新启动的机器（容器/CI runner）monotonic 可能很小，
            # 首次调用仍必须立即清理，不能被“距 0 秒”误判为未到期
            with patch.object(renderer.time, "monotonic", return_value=120.0):
                image_renderer.prune_if_due()
                self.assertFalse(expired.exists())
                # 间隔内不重复清理
                again = Path(tmp) / "compact-20200101-000001-000.png"
                again.write_bytes(b"x")
                os.utime(again, (old, old))
                image_renderer.prune_if_due()
                self.assertTrue(again.exists())


class RateLimitTests(unittest.TestCase):
    def test_repeat_sender_within_cooldown_rejected(self) -> None:
        plugin = SimpleNamespace(_last_request={})
        first = SimpleNamespace(get_sender_id=lambda: "user-1")
        again = SimpleNamespace(get_sender_id=lambda: "user-1")
        other = SimpleNamespace(get_sender_id=lambda: "user-2")
        self.assertFalse(HostMonitorPlugin._rate_limited(plugin, first))
        self.assertTrue(HostMonitorPlugin._rate_limited(plugin, again))
        # 被拒绝的尝试不刷新计时；其他发送者不受影响
        self.assertFalse(HostMonitorPlugin._rate_limited(plugin, other))


class SnapshotCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_snapshot_reused_within_ttl(self) -> None:
        plugin = object.__new__(HostMonitorPlugin)
        plugin._snapshot_lock = asyncio.Lock()
        plugin._snapshot_cache = {}
        plugin.cache_ttl = 60.0
        plugin._snapshot = AsyncMock(return_value={"ok": True})
        first = await plugin._get_snapshot(include_deep=False, process_mode="count")
        second = await plugin._get_snapshot(include_deep=False, process_mode="count")
        self.assertEqual(first, {"ok": True})
        self.assertEqual(plugin._snapshot.await_count, 1)
        plugin.cache_ttl = 0.0
        await plugin._get_snapshot(include_deep=False, process_mode="count")
        self.assertEqual(plugin._snapshot.await_count, 2)


if __name__ == "__main__":
    unittest.main()
