"""collector.py 补充单测：cgroup 限额、扩展命令缓存、cgroup 内存口径修正。

只依赖标准库，并直接按文件路径加载 collector 模块，因此不依赖插件包名、
AstrBot 环境或运行平台（collector.py 本身不导入 astrbot，无需 stub）。
cgroup 文件全部通过 patch(read_text) 伪造；语义按 Linux（cgroup v1/v2、/proc）
设计，在非 Linux 开发机上同样可以运行。
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

COLLECTOR_PATH = Path(__file__).resolve().parents[1] / "collector.py"

GIB = 1024 ** 3
MIB = 1024 ** 2


def _load_collector():
    """按文件路径加载 collector，避免与插件包导入路径耦合。"""
    spec = importlib.util.spec_from_file_location("collector_under_test", COLLECTOR_PATH)
    if spec is None or spec.loader is None:  # pragma: no cover - 文件缺失时才会发生
        raise RuntimeError(f"无法加载 collector.py: {COLLECTOR_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


collector = _load_collector()


class FakeCgroupFS:
    """用 dict 模拟 cgroup 文件系统；未提供的路径按“文件不存在”抛 FileNotFoundError。"""

    def __init__(self, files: dict[str, str]) -> None:
        self.files = files

    def read(self, path: str, *_args, **_kwargs) -> str:
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]


def read_limits(files: dict[str, str]) -> dict:
    """在伪造的 cgroup 文件系统下调用 read_cgroup_limits。"""
    fake = FakeCgroupFS(files)
    with patch.object(collector, "read_text", fake.read):
        return collector.read_cgroup_limits()


class CgroupV2ReadTests(unittest.TestCase):
    """cgroup v2 文件解析。"""

    def test_v2_numeric_limits(self) -> None:
        limits = read_limits(
            {
                collector.CGROUP_V2_MEMORY_MAX: "2147483648",
                collector.CGROUP_V2_MEMORY_CURRENT: "536870912",
                collector.CGROUP_V2_CPU_MAX: "400000 100000",
            }
        )
        self.assertEqual(limits["memory_limit"], 2 * GIB)
        self.assertEqual(limits["memory_current"], 512 * MIB)
        self.assertEqual(limits["cpu_cores"], 4.0)

    def test_v2_max_means_unlimited(self) -> None:
        limits = read_limits(
            {
                collector.CGROUP_V2_MEMORY_MAX: "max",
                collector.CGROUP_V2_MEMORY_CURRENT: "104857600",
                collector.CGROUP_V2_CPU_MAX: "max 100000",
            }
        )
        self.assertIsNone(limits["memory_limit"])
        self.assertEqual(limits["memory_current"], 100 * MIB)
        self.assertIsNone(limits["cpu_cores"])

    def test_v2_memory_current_missing_is_none(self) -> None:
        limits = read_limits({collector.CGROUP_V2_MEMORY_MAX: "1073741824"})
        self.assertEqual(limits["memory_limit"], 1 * GIB)
        self.assertIsNone(limits["memory_current"])
        # 没有任何 CPU 文件时也是 None，而不是异常
        self.assertIsNone(limits["cpu_cores"])

    def test_v2_malformed_values_are_none(self) -> None:
        limits = read_limits(
            {
                collector.CGROUP_V2_MEMORY_MAX: "not-a-number",
                collector.CGROUP_V2_MEMORY_CURRENT: "",
                collector.CGROUP_V2_CPU_MAX: "bogus",
            }
        )
        self.assertIsNone(limits["memory_limit"])
        self.assertIsNone(limits["memory_current"])
        self.assertIsNone(limits["cpu_cores"])

    def test_v2_zero_memory_limit_is_none(self) -> None:
        limits = read_limits({collector.CGROUP_V2_MEMORY_MAX: "0"})
        self.assertIsNone(limits["memory_limit"])


class CgroupV1ReadTests(unittest.TestCase):
    """cgroup v1 回退路径。"""

    def test_v1_fallback_when_v2_files_missing(self) -> None:
        limits = read_limits(
            {
                collector.CGROUP_V1_MEMORY_LIMIT: "1073741824",
                collector.CGROUP_V1_MEMORY_USAGE: "268435456",
                collector.CGROUP_V1_CPU_QUOTA: "50000",
                collector.CGROUP_V1_CPU_PERIOD: "100000",
            }
        )
        self.assertEqual(limits["memory_limit"], 1 * GIB)
        self.assertEqual(limits["memory_current"], 256 * MIB)
        self.assertEqual(limits["cpu_cores"], 0.5)

    def test_v1_unlimited_sentinel_is_none(self) -> None:
        limits = read_limits(
            {
                # 内核用接近 ULONG_MAX 的哨兵值表示“不限制”
                collector.CGROUP_V1_MEMORY_LIMIT: "9223372036854771712",
                collector.CGROUP_V1_MEMORY_USAGE: "268435456",
                collector.CGROUP_V1_CPU_QUOTA: "-1",
                collector.CGROUP_V1_CPU_PERIOD: "100000",
            }
        )
        self.assertIsNone(limits["memory_limit"])
        self.assertEqual(limits["memory_current"], 256 * MIB)
        self.assertIsNone(limits["cpu_cores"])

    def test_all_files_missing_returns_none_dict(self) -> None:
        limits = read_limits({})
        self.assertEqual(
            limits,
            {"memory_limit": None, "memory_current": None, "cpu_cores": None},
        )

    def test_never_raises_on_read_error(self) -> None:
        with patch.object(collector, "read_text", side_effect=PermissionError("denied")):
            limits = collector.read_cgroup_limits()
        self.assertEqual(
            limits,
            {"memory_limit": None, "memory_current": None, "cpu_cores": None},
        )


class ApplyCgroupMemoryTests(unittest.TestCase):
    """apply_cgroup_memory 的覆盖 / 透传语义。"""

    def host_memory(self) -> dict:
        return {
            "total": 16 * GIB,
            "used": 12 * GIB,
            "available": 4 * GIB,
            "free": 1 * GIB,
            "buffers": 256 * MIB,
            "cached": 3 * GIB,
            "percent": 75.0,
            "source": "proc",
        }

    def test_override_when_limit_within_host_memory(self) -> None:
        memory = self.host_memory()
        result = collector.apply_cgroup_memory(
            memory,
            {"memory_limit": 2 * GIB, "memory_current": 512 * MIB, "cpu_cores": 2.0},
        )
        self.assertEqual(result["total"], 2 * GIB)
        self.assertEqual(result["used"], 512 * MIB)
        self.assertEqual(result["available"], 2 * GIB - 512 * MIB)
        self.assertAlmostEqual(result["percent"], 25.0)
        self.assertEqual(result["source"], "cgroup")
        # /proc 的宿主机全局字段在容器口径下无意义，应被清零
        self.assertEqual(result["free"], 0)
        self.assertEqual(result["buffers"], 0)
        self.assertEqual(result["cached"], 0)

    def test_input_dict_not_mutated(self) -> None:
        memory = self.host_memory()
        collector.apply_cgroup_memory(
            memory, {"memory_limit": 2 * GIB, "memory_current": 512 * MIB}
        )
        self.assertEqual(memory["total"], 16 * GIB)
        self.assertEqual(memory["used"], 12 * GIB)
        self.assertEqual(memory["source"], "proc")

    def test_passthrough_when_limit_is_none(self) -> None:
        memory = self.host_memory()
        result = collector.apply_cgroup_memory(
            memory, {"memory_limit": None, "memory_current": None}
        )
        self.assertEqual(result["total"], 16 * GIB)
        self.assertEqual(result["used"], 12 * GIB)
        self.assertEqual(result["source"], "proc")
        self.assertEqual(result["buffers"], 256 * MIB)

    def test_passthrough_when_limit_exceeds_host_memory(self) -> None:
        # 例：cgroup 读到的限额比宿主机物理内存还大，应视为未设限
        memory = self.host_memory()
        result = collector.apply_cgroup_memory(
            memory, {"memory_limit": 32 * GIB, "memory_current": 1 * GIB}
        )
        self.assertEqual(result["total"], 16 * GIB)
        self.assertEqual(result["source"], "proc")

    def test_passthrough_when_limit_zero(self) -> None:
        memory = self.host_memory()
        result = collector.apply_cgroup_memory(memory, {"memory_limit": 0})
        self.assertEqual(result["total"], 16 * GIB)
        self.assertEqual(result["source"], "proc")

    def test_missing_current_falls_back_to_proc_used(self) -> None:
        memory = self.host_memory()
        memory["used"] = 1 * GIB
        result = collector.apply_cgroup_memory(memory, {"memory_limit": 4 * GIB})
        self.assertEqual(result["used"], 1 * GIB)
        self.assertEqual(result["available"], 3 * GIB)
        self.assertEqual(result["source"], "cgroup")

    def test_current_clamped_to_limit(self) -> None:
        memory = self.host_memory()
        result = collector.apply_cgroup_memory(
            memory, {"memory_limit": 1 * GIB, "memory_current": 2 * GIB}
        )
        self.assertEqual(result["used"], 1 * GIB)
        self.assertEqual(result["available"], 0)
        self.assertAlmostEqual(result["percent"], 100.0)


class ExtendedCacheTests(unittest.TestCase):
    """_cached_extended 的 TTL / 异常语义。"""

    def setUp(self) -> None:
        collector._extended_cache.clear()

    def tearDown(self) -> None:
        collector._extended_cache.clear()

    def test_cached_within_ttl(self) -> None:
        calls: list[int] = []

        def factory() -> list[str]:
            calls.append(1)
            return ["NVIDIA GeForce RTX 4090"]

        with patch.object(collector.time, "monotonic", side_effect=[100.0, 110.0]):
            first = collector._cached_extended("gpu", factory)
            second = collector._cached_extended("gpu", factory)

        self.assertEqual(first, ["NVIDIA GeForce RTX 4090"])
        self.assertIs(first, second)
        self.assertEqual(len(calls), 1, "TTL 内不应重复执行外部命令")

    def test_refreshes_after_ttl(self) -> None:
        calls: list[int] = []

        def factory() -> int:
            calls.append(1)
            return len(calls)

        # TTL = 30s；第二次调用距离首次 31s，应重新执行
        with patch.object(collector.time, "monotonic", side_effect=[100.0, 131.0]):
            first = collector._cached_extended("containers", factory)
            second = collector._cached_extended("containers", factory)

        self.assertEqual((first, second), (1, 2))
        self.assertEqual(len(calls), 2)

    def test_patched_ttl_constant_is_respected(self) -> None:
        calls: list[int] = []

        def factory() -> str:
            calls.append(1)
            return "ok"

        # 模块常量在运行时读取：把 TTL 改成 5s 后，间隔 6s 必须刷新
        with patch.object(collector, "EXTENDED_CACHE_TTL", 5.0):
            with patch.object(collector.time, "monotonic", side_effect=[100.0, 106.0]):
                collector._cached_extended("gpu", factory)
                collector._cached_extended("gpu", factory)

        self.assertEqual(len(calls), 2)

    def test_exception_not_cached(self) -> None:
        def failing() -> None:
            raise RuntimeError("nvidia-smi failed")

        with patch.object(collector.time, "monotonic", side_effect=[100.0, 100.0]):
            self.assertIsNone(collector._cached_extended("gpu", failing))
            self.assertNotIn("gpu", collector._extended_cache)
            # 失败后立刻重试应被允许，成功结果随后进入缓存
            self.assertEqual(
                collector._cached_extended("gpu", lambda: {"total": 1}),
                {"total": 1},
            )
        self.assertEqual(collector._extended_cache["gpu"][1], {"total": 1})

    def test_none_result_is_cached(self) -> None:
        calls: list[int] = []

        def factory() -> None:
            calls.append(1)
            return None

        with patch.object(collector.time, "monotonic", side_effect=[100.0, 101.0]):
            self.assertIsNone(collector._cached_extended("containers", factory))
            self.assertIsNone(collector._cached_extended("containers", factory))
        self.assertEqual(len(calls), 1, "命令不存在（None）也应缓存，避免反复探测")


class UserNameTests(unittest.TestCase):
    """_user_name 在无 pwd 模块时的降级行为。"""

    def setUp(self) -> None:
        collector._user_cache.clear()

    def tearDown(self) -> None:
        collector._user_cache.clear()

    def test_pwd_none_returns_uid(self) -> None:
        with patch.object(collector, "pwd", None):
            self.assertEqual(collector._user_name(1000), "1000")
        # 降级结果不应写入缓存，之后 pwd 可用时仍能解析真实用户名
        self.assertNotIn(1000, collector._user_cache)

    def test_pwd_available_uses_name(self) -> None:
        class _Pw:
            pw_name = "www-data"

        class _Pwd:
            @staticmethod
            def getpwuid(_uid: int):
                return _Pw()

        with patch.object(collector, "pwd", _Pwd()):
            self.assertEqual(collector._user_name(33), "www-data")
        self.assertEqual(collector._user_cache[33], "www-data")


class CollectMemorySourceTests(unittest.TestCase):
    """/proc 口径的内存默认带 source=proc（供 cgroup 覆盖时区分来源）。"""

    MEMINFO = "\n".join(
        [
            "MemTotal:       16384000 kB",
            "MemFree:         2048000 kB",
            "MemAvailable:    8192000 kB",
            "Buffers:          102400 kB",
            "Cached:          4096000 kB",
            "SwapTotal:       2097152 kB",
            "SwapFree:        1048576 kB",
        ]
    )

    def test_collect_memory_marks_proc_source(self) -> None:
        def fake_read(path: str, *_args, **_kwargs) -> str:
            if path == collector.PROC_MEMINFO:
                return self.MEMINFO
            raise FileNotFoundError(path)

        with patch.object(collector, "read_text", fake_read):
            data = collector.collect_memory()

        memory = data["memory"]
        self.assertEqual(memory["source"], "proc")
        self.assertEqual(memory["total"], 16384000 * 1024)
        self.assertEqual(memory["used"], (16384000 - 8192000) * 1024)
        self.assertEqual(data["swap"]["total"], 2097152 * 1024)


class CgroupSwapTests(unittest.TestCase):
    """容器内 swap 按 cgroup 限额修正。"""

    def test_v2_swap_limits(self) -> None:
        fake = FakeCgroupFS(
            {
                collector.CGROUP_V2_SWAP_MAX: str(1 * GIB),
                collector.CGROUP_V2_SWAP_CURRENT: str(256 * MIB),
            }
        )
        with patch.object(collector, "read_text", fake.read):
            limits = collector.read_cgroup_swap_limits()
        self.assertEqual(limits, {"swap_limit": 1 * GIB, "swap_current": 256 * MIB})
        swap = collector.apply_cgroup_swap(
            {"total": 8 * GIB, "used": 4 * GIB, "free": 4 * GIB, "percent": 50.0}, limits
        )
        self.assertEqual(swap["total"], 1 * GIB)
        self.assertEqual(swap["used"], 256 * MIB)
        self.assertEqual(swap["free"], 1 * GIB - 256 * MIB)
        self.assertAlmostEqual(swap["percent"], 25.0)
        self.assertEqual(swap["source"], "cgroup")

    def test_v2_unlimited_clears_host_swap(self) -> None:
        fake = FakeCgroupFS({collector.CGROUP_V2_SWAP_MAX: "max"})
        with patch.object(collector, "read_text", fake.read):
            limits = collector.read_cgroup_swap_limits()
        self.assertIsNone(limits["swap_limit"])
        swap = collector.apply_cgroup_swap(
            {"total": 8 * GIB, "used": 4 * GIB, "free": 4 * GIB, "percent": 50.0}, limits
        )
        self.assertEqual(swap["total"], 0)
        self.assertEqual(swap["used"], 0)

    def test_v1_memsw_minus_memory(self) -> None:
        fake = FakeCgroupFS(
            {
                collector.CGROUP_V1_SWAP_LIMIT: str(3 * GIB),
                collector.CGROUP_V1_MEMORY_LIMIT: str(1 * GIB),
                collector.CGROUP_V1_SWAP_USAGE: str(1 * GIB + 128 * MIB),
                collector.CGROUP_V1_MEMORY_USAGE: str(256 * MIB),
            }
        )
        with patch.object(collector, "read_text", fake.read):
            limits = collector.read_cgroup_swap_limits()
        self.assertEqual(limits["swap_limit"], 2 * GIB)
        self.assertEqual(limits["swap_current"], 1 * GIB - 128 * MIB)


if __name__ == "__main__":
    unittest.main()
