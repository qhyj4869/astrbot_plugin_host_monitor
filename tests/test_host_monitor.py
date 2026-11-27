from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

PLUGIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_DIR.parent))

from astrbot_plugin_host_monitor import collector, renderer, textreports  # noqa: E402
from astrbot_plugin_host_monitor.main import HostMonitorPlugin  # noqa: E402


def sample_snapshot() -> dict:
    return {
        "scope": {"mode": "host", "label": "宿主机（KVM 虚拟机）"},
        "host": {"os": "Ubuntu 24.04.5 LTS", "kernel": "6.8.0-test", "arch": "x86_64"},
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
        "temperature": None,
        "gpu": None,
        "containers": None,
        "battery": None,
        "errors": [],
    }


class ReportTests(unittest.TestCase):
    def test_compact_uses_listen_count_and_scope(self) -> None:
        report = textreports.build_compact_report(sample_snapshot())
        self.assertIn("网络监听:7个", report)
        self.assertNotIn("网络监听:99个", report)
        self.assertIn("数据范围:宿主机（KVM 虚拟机）", report)

    def test_detail_includes_configured_disk_path(self) -> None:
        report = textreports.build_detail_report(sample_snapshot(), disk_path="/www")
        self.assertIn("/dev/sdc1 → /www", report)

    def test_detail_shows_extended_metrics_when_present(self) -> None:
        snapshot = sample_snapshot()
        snapshot["containers"] = {"total": 5, "running": 3, "stopped": 2}
        report = textreports.build_detail_report(snapshot)
        self.assertIn("【扩展指标】", report)
        self.assertIn("Docker:运行 3 / 总计 5，停止 2", report)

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


class CollectorTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def static_snapshot() -> dict:
        return {
            "host": {"virtualization": "KVM 虚拟机"},
            "scope": {"mode": "host", "label": "宿主机（KVM 虚拟机）"},
            "cpu_static": {"model": "Test CPU", "logical_cores": 2, "physical_cores": 2},
            "memory": {"memory": {"total": 1000}, "swap": {"total": 0}},
            "load": {"load1": 0.5, "load5": 0.4, "load15": 0.3},
            "uptime": (3600.0, 1000.0),
            "partitions": [],
            "connections": {},
            "interfaces": [],
            "temperature": None,
            "gpu": None,
            "containers": None,
            "battery": None,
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
        for key in ("admin_only", "allowed_users", "extended_metrics", "snapshot_cache_ttl"):
            self.assertIn(key, schema)


if __name__ == "__main__":
    unittest.main()
