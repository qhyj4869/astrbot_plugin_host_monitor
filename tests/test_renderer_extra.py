"""renderer 纯函数测试（不需要 playwright）。

只覆盖高度裁剪逻辑 `clip_height`：它决定详情卡片是否要截断，
属于纯计算，与浏览器完全解耦。注意本文件只能在 Ubuntu/Linux 上跑，
因为 renderer 通过 .collector 间接导入 pwd。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_DIR.parent))

from astrbot_plugin_host_monitor import renderer  # noqa: E402


class ClipHeightTests(unittest.TestCase):
    """clip_height 的边界行为。"""

    def test_within_limit_returns_none(self):
        """内容没超过上限：返回 None，交给整页截图。"""
        self.assertIsNone(renderer.clip_height(800, 2400))

    def test_over_limit_returns_max_height(self):
        """内容超过上限：返回上限高度。"""
        self.assertEqual(renderer.clip_height(5000, 2400), 2400)

    def test_exactly_at_limit_returns_none(self):
        """恰好等于上限不算超限。"""
        self.assertIsNone(renderer.clip_height(2400, 2400))

    def test_zero_or_negative_returns_none(self):
        """非法高度（测量失败等）一律回退整页截图。"""
        self.assertIsNone(renderer.clip_height(0, 2400))
        self.assertIsNone(renderer.clip_height(-1, 2400))
        self.assertIsNone(renderer.clip_height(-5000, 2400))

    def test_custom_max_height_respected(self):
        """自定义上限生效，且默认上限就是模块常量。"""
        self.assertEqual(renderer.clip_height(1000, 600), 600)
        self.assertIsNone(renderer.clip_height(600, 600))
        self.assertEqual(renderer.MAX_IMAGE_HEIGHT, 2400)
        self.assertEqual(renderer.clip_height(3000), 2400)


class CompactLayoutTests(unittest.TestCase):
    def test_compact_html_uses_narrow_viewport(self):
        html = renderer.build_compact_html({})
        self.assertIn(f"width: {renderer.COMPACT_VIEWPORT_WIDTH}px", html)
        self.assertNotIn(f"width: {renderer.VIEWPORT_WIDTH}px", html)

    def test_detail_html_keeps_wide_viewport(self):
        html = renderer.build_detail_html({})
        self.assertIn(f"width: {renderer.VIEWPORT_WIDTH}px", html)


if __name__ == "__main__":
    unittest.main()
