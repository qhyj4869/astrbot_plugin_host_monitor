"""用真实 /proc 样本校验 collector 的解析逻辑。

样本放在 ``tests/fixtures/``，内容取自 Ubuntu 主机的真实输出（只把数值
调整成便于断言的组合）。测试通过替换 ``collector.read_text`` 让解析函数
读到样本，而不是读取运行测试的机器上的 /proc，因此结果与宿主环境无关。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

PLUGIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_DIR.parent))

# collector 只依赖标准库，不需要 stub astrbot；这里沿用现有测试的导入方式，
# 保证包路径与 test_host_monitor.py 一致。
from astrbot_plugin_host_monitor import collector  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"

# 磁盘统计使用 512 字节扇区（collector.SECTOR_SIZE），断言里写死便于发现口径变化
SECTOR = 512
GIB = 1024**3


def fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def proc_files() -> dict[str, str]:
    """collector 会读取的伪文件路径 -> 对应样本内容。"""
    return {
        "/proc/stat": fixture_text("proc_stat.txt"),
        "/proc/meminfo": fixture_text("proc_meminfo.txt"),
        "/proc/diskstats": fixture_text("proc_diskstats.txt"),
        "/proc/net/dev": fixture_text("proc_net_dev.txt"),
        "/proc/mounts": fixture_text("proc_mounts.txt"),
        "/proc/uptime": fixture_text("proc_uptime.txt"),
        "/proc/net/tcp": fixture_text("proc_net_tcp.txt"),
        "/proc/net/tcp6": fixture_text("proc_net_tcp6.txt"),
        "/proc/net/udp": fixture_text("proc_net_udp.txt"),
        "/proc/net/udp6": fixture_text("proc_net_udp6.txt"),
    }


def fake_read_text(path: str) -> str:
    """已知路径返回样本；其余路径抛 OSError，模拟文件不存在。"""
    try:
        return proc_files()[path]
    except KeyError:
        raise OSError(f"测试未提供 {path} 的样本") from None


class FixtureMappingTests(unittest.TestCase):
    def test_unknown_path_raises_oserror(self) -> None:
        with self.assertRaises(OSError):
            fake_read_text("/proc/does-not-exist")

    def test_all_expected_paths_are_mapped(self) -> None:
        self.assertEqual(len(proc_files()), 10)


class CpuTimesTests(unittest.TestCase):
    def test_cpu_lines_parsed_per_core(self) -> None:
        with patch.object(collector, "read_text", side_effect=fake_read_text):
            times = collector.read_cpu_times()
        # intr / ctxt 等非 cpu 行会让解析提前结束，因此只应得到 3 条（整机 + 2 核）
        self.assertEqual(len(times), 3)
        # [idle + iowait, 全部字段之和]
        self.assertEqual(times[0], [16338263, 18481470])
        self.assertEqual(times[1], [8169134, 9240736])
        self.assertEqual(times[2], [8169129, 9240734])
        # 整机行应等于两个核心之和
        self.assertEqual(times[0][1], times[1][1] + times[2][1])

    def test_compute_usage_from_fixture_samples(self) -> None:
        with patch.object(collector, "read_text", side_effect=fake_read_text):
            before = collector.read_cpu_times()
        # 每个样本都增加 500 空闲、1000 总时间 -> 使用率 50%
        after = [[idle + 500, total + 1000] for idle, total in before]
        total_usage, per_core = collector.compute_cpu_usage(before, after)
        self.assertAlmostEqual(total_usage, 50.0)
        self.assertEqual(per_core, [50.0, 50.0])


class MemoryTests(unittest.TestCase):
    def test_memory_and_swap_bytes(self) -> None:
        with patch.object(collector, "read_text", side_effect=fake_read_text):
            memory = collector.collect_memory()
        mem = memory["memory"]
        self.assertEqual(mem["total"], 16384000 * 1024)
        self.assertEqual(mem["available"], 9830400 * 1024)
        self.assertEqual(mem["used"], 6553600 * 1024)  # total - available
        self.assertEqual(mem["free"], 1048576 * 1024)
        self.assertEqual(mem["buffers"], 65536 * 1024)
        # cached = Cached + SReclaimable - Shmem
        self.assertEqual(mem["cached"], (6291456 + 163840 - 32768) * 1024)
        self.assertAlmostEqual(mem["percent"], 40.0)

        swap = memory["swap"]
        self.assertEqual(swap["total"], 2097152 * 1024)
        self.assertEqual(swap["free"], 1572864 * 1024)
        self.assertEqual(swap["used"], 524288 * 1024)
        self.assertAlmostEqual(swap["percent"], 25.0)


class DiskIOTests(unittest.TestCase):
    def test_whole_disk_totals_exclude_partitions_and_dm(self) -> None:
        with patch.object(collector, "read_text", side_effect=fake_read_text):
            read_bytes, write_bytes = collector.read_disk_io()
        # 只累加 sda 与 nvme0n1 两张整盘；sda1 / nvme0n1p1 是分区，
        # dm-0 在有物理整盘时被排除，loop0 不是磁盘
        self.assertEqual(read_bytes, (9876543 + 12345678) * SECTOR)
        self.assertEqual(write_bytes, (8765432 + 2345678) * SECTOR)
        self.assertNotIn(111111 * SECTOR, (read_bytes, write_bytes))

    def test_falls_back_to_dm_device_without_physical_disk(self) -> None:
        text = (
            " 253 0 dm-0 111111 0 111111 1000 111112 0 222222 2000 "
            "0 500 3000 0 0 0 0 0 0\n"
            "   8 1 sda1 500000 12345 5000000 23456 400000 23456 4000000 "
            "34567 0 5678 98765 0 0 0 0 0 0\n"
        )
        with patch.object(collector, "read_text", return_value=text):
            read_bytes, write_bytes = collector.read_disk_io()
        self.assertEqual(read_bytes, 111111 * SECTOR)
        self.assertEqual(write_bytes, 222222 * SECTOR)


class NetCountersTests(unittest.TestCase):
    def test_default_skips_loopback_and_virtual(self) -> None:
        with patch.object(collector, "read_text", side_effect=fake_read_text):
            counters = collector.read_net_iface_counters()
            sent, received = collector.read_net_counters()
        # 默认只统计 eth0：lo 与 veth / docker0 都被过滤
        self.assertEqual(counters, {"eth0": (123456789, 987654321)})
        self.assertEqual((sent, received), (123456789, 987654321))

    def test_include_virtual_adds_veth_and_docker(self) -> None:
        with patch.object(collector, "read_text", side_effect=fake_read_text):
            counters = collector.read_net_iface_counters(include_virtual=True)
            sent, received = collector.read_net_counters(include_virtual=True)
        self.assertEqual(
            counters,
            {
                "eth0": (123456789, 987654321),
                "veth1234": (4444444, 5555555),
                "docker0": (1111111, 2222222),
            },
        )
        self.assertNotIn("lo", counters)
        self.assertEqual((sent, received), (129012344, 995432098))

    def test_explicit_interface_selection(self) -> None:
        with patch.object(collector, "read_text", side_effect=fake_read_text):
            # 显式指定时不受虚拟网卡过滤影响，lo 也可以采集
            self.assertEqual(
                collector.read_net_iface_counters("veth1234"),
                {"veth1234": (4444444, 5555555)},
            )
            self.assertEqual(collector.read_net_counters("lo"), (1234567890, 1234567890))
            self.assertEqual(collector.read_net_iface_counters("eth9"), {})
            self.assertEqual(collector.read_net_counters("eth9"), (0, 0))


class PartitionTests(unittest.TestCase):
    def test_partitions_from_fixture_mounts(self) -> None:
        usage = {
            "/": (40.0, 100 * GIB, 40 * GIB, 60 * GIB),
            "/data": (25.0, 200 * GIB, 50 * GIB, 150 * GIB),
            "/mnt/my disk": (10.0, 10 * GIB, 1 * GIB, 9 * GIB),
        }
        calls: list[str] = []

        def fake_statvfs(path: str):
            calls.append(path)
            return usage[path]

        with (
            patch.object(collector, "read_text", side_effect=fake_read_text),
            patch.object(collector, "statvfs_usage", side_effect=fake_statvfs),
        ):
            partitions = collector.collect_partitions("/")

        by_mount = {item["mountpoint"]: item for item in partitions}
        self.assertEqual(set(by_mount), {"/", "/data", "/mnt/nfs", "/mnt/my disk"})
        self.assertEqual(partitions[0]["mountpoint"], "/")  # 根分区始终排在最前

        self.assertEqual(by_mount["/"]["device"], "/dev/sda1")
        self.assertAlmostEqual(by_mount["/"]["percent"], 40.0)
        self.assertEqual(by_mount["/"]["total"], 100 * GIB)

        self.assertEqual(by_mount["/data"]["device"], "/dev/sdb1")
        self.assertAlmostEqual(by_mount["/data"]["percent"], 25.0)
        self.assertEqual(by_mount["/data"]["used"], 50 * GIB)

        # 网络文件系统只按 /proc/mounts 上报，容量为 0 且绝不调用 statvfs
        nfs = by_mount["/mnt/nfs"]
        self.assertEqual(nfs["fstype"], "nfs4")
        self.assertEqual((nfs["total"], nfs["used"], nfs["avail"]), (0, 0, 0))
        self.assertAlmostEqual(nfs["percent"], 0.0)

        # \040 转义在调用 statvfs 之前就已解码为空格
        escaped = by_mount["/mnt/my disk"]
        self.assertEqual(escaped["total"], 10 * GIB)
        self.assertNotIn("/mnt/my\\040disk", by_mount)

        # tmpfs 属于伪文件系统，直接排除
        self.assertNotIn("/run", by_mount)

        self.assertEqual(sorted(calls), ["/", "/data", "/mnt/my disk"])


class ConnectionTests(unittest.TestCase):
    def test_connection_counts(self) -> None:
        with patch.object(collector, "read_text", side_effect=fake_read_text):
            counts = collector.collect_connections()
        self.assertEqual(counts["tcp"], 5)
        self.assertEqual(counts["tcp6"], 2)
        self.assertEqual(counts["udp"], 2)
        self.assertEqual(counts["udp6"], 1)
        self.assertEqual(counts["total"], 5 + 2 + 2 + 1)
        # 状态位只对 tcp / tcp6 统计：3+1 established, 1+1 listen, 1 time_wait
        self.assertEqual(counts["established"], 4)
        self.assertEqual(counts["listen"], 2)
        self.assertEqual(counts["time_wait"], 1)

    def test_missing_proc_file_is_tolerated(self) -> None:
        tcp = fixture_text("proc_net_tcp.txt")

        def only_tcp(path: str) -> str:
            if path == "/proc/net/tcp":
                return tcp
            raise OSError(f"测试未提供 {path} 的样本")

        with patch.object(collector, "read_text", side_effect=only_tcp):
            counts = collector.collect_connections()
        self.assertEqual(counts["tcp"], 5)
        self.assertEqual(counts["total"], 5)


class UptimeTests(unittest.TestCase):
    def test_uptime_and_boot_time(self) -> None:
        clock = SimpleNamespace(time=lambda: 1_700_000_000)
        with (
            patch.object(collector, "read_text", side_effect=fake_read_text),
            patch.object(collector, "time", clock),
        ):
            uptime, boot_time = collector.collect_uptime()
        self.assertAlmostEqual(uptime, 123456.78)
        self.assertAlmostEqual(boot_time, 1_700_000_000 - 123456.78)


if __name__ == "__main__":
    unittest.main()
