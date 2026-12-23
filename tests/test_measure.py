"""低频抽测逻辑单测：不联网。"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from iptvhd import pipeline
from iptvhd.models import Stream
from iptvhd.service import _due_tasks
from iptvhd.settings import Settings, _clean_times, coerce_panel


def _settings(root: Path) -> Settings:
    return Settings(root=root)


class TestMeasureRound(unittest.TestCase):
    def test_enable_measure_only_touches_yangshipin(self):
        sources = [
            {"type": "yangshipin", "name": "主源", "resolve": False, "verify_segment": False},
            {"type": "subscription", "name": "订阅", "url": "http://x/a.m3u"},
        ]
        out = pipeline._enable_measure(sources)
        self.assertTrue(out[0]["resolve"])
        self.assertTrue(out[0]["verify_segment"])
        # 非主源不动
        self.assertNotIn("resolve", out[1])
        # 原列表不被污染
        self.assertFalse(sources[0]["resolve"])

    def test_apply_measure_cache_backfills_by_slug(self):
        root = Path(tempfile.mkdtemp())
        settings = _settings(root)
        (settings.data_dir).mkdir(parents=True, exist_ok=True)
        pipeline._save_measure(settings, {
            "cctv1": {"bandwidth": 6000000, "speed_mbps": 12.3, "delay_ms": 80, "at": "2026-11-07 10:00:00"},
        })
        s = Stream(url="", slug="cctv1", raw_name="CCTV-1")
        pipeline._apply_measure_cache([s], settings)
        self.assertEqual(s.bandwidth, 6000000)
        self.assertEqual(s.speed_mbps, 12.3)
        self.assertEqual(s.delay_ms, 80)
        self.assertEqual(s.note, "历史抽测")

    def test_apply_measure_cache_keeps_existing_values(self):
        root = Path(tempfile.mkdtemp())
        settings = _settings(root)
        (settings.data_dir).mkdir(parents=True, exist_ok=True)
        pipeline._save_measure(settings, {
            "cctv1": {"bandwidth": 6000000, "speed_mbps": 12.3, "delay_ms": 80},
        })
        # 已有真实测速值的流不应被历史值覆盖
        s = Stream(url="", slug="cctv1", raw_name="CCTV-1", bandwidth=8000000, speed_mbps=15.0)
        pipeline._apply_measure_cache([s], settings)
        self.assertEqual(s.bandwidth, 8000000)
        self.assertEqual(s.speed_mbps, 15.0)

    def test_extract_measure_roundtrip(self):
        root = Path(tempfile.mkdtemp())
        settings = _settings(root)
        (settings.data_dir).mkdir(parents=True, exist_ok=True)
        s = Stream(url="", slug="hnws", raw_name="湖南卫视", bandwidth=5000000, speed_mbps=9.1, delay_ms=60)
        pipeline._extract_measure([s], settings)
        cache = pipeline._load_measure(settings)
        self.assertIn("hnws", cache)
        self.assertEqual(cache["hnws"]["bandwidth"], 5000000)

    def test_measure_round_cycles(self):
        """旧的「每 N 轮抽测」已废弃：轮次计数器不再决定抽测，也不再被读取。"""
        root = Path(tempfile.mkdtemp())
        settings = _settings(root)
        (settings.data_dir).mkdir(parents=True, exist_ok=True)
        counter = settings.data_dir / "measure_round"
        counter.write_text("3", encoding="utf-8")
        # 没有按轮次的入口了，计数器原样不动
        self.assertFalse(hasattr(pipeline, "_is_measure_round"))
        self.assertEqual(counter.read_text(encoding="utf-8"), "3")


class TestMeasureSchedule(unittest.TestCase):
    def test_clean_times(self):
        self.assertEqual(
            _clean_times([15, "3", "03:30", "05：00", "25:00", "3:60", "x", None, True, ""]),
            ["03:00", "03:30", "05:00", "15:00"],
        )
        self.assertEqual(_clean_times("3, 15:20，21:30"), ["03:00", "15:20", "21:30"])
        self.assertEqual(_clean_times([["bad"]]), [])
        self.assertEqual(_clean_times([]), [])
        self.assertEqual(_clean_times(""), [])

    def test_measure_times_default_and_empty(self):
        root = Path(tempfile.mkdtemp())
        s = Settings(root=root)
        # 老配置没这一项 → 默认每天 02:00 抽一次（替代旧的每 4 轮一次）
        self.assertEqual(s.measure_times, ["02:00"])
        self.assertEqual(s.ysp_times, [])
        self.assertFalse(s.ysp_independent)
        s2 = Settings(root=root, panel={"measure_times": [], "ysp_times": ["03:00", "15:30"]})
        self.assertEqual(s2.measure_times, [])          # 显式清空 = 关闭抽测
        self.assertEqual(s2.ysp_times, ["03:00", "15:30"])
        self.assertTrue(s2.ysp_independent)

    def test_coerce_panel_times(self):
        clean = coerce_panel({"ysp_times": ["3", "15:30", "99:00"], "measure_times": ["02:00", "2:0"]})
        self.assertEqual(clean["ysp_times"], ["03:00", "15:30"])
        self.assertEqual(clean["measure_times"], ["02:00"])


class TestDueTasks(unittest.TestCase):
    def _settings(self, **panel) -> Settings:
        return Settings(root=Path(tempfile.mkdtemp()), panel=panel)

    def test_ysp_time_fires_once_per_slot(self):
        s = self._settings(interval_hours=0, ysp_times=["03:00", "15:30"], measure_times=[])
        done: dict[str, str] = {}
        now = datetime(2026, 12, 23, 3, 0, 5)
        self.assertEqual(_due_tasks(s, now, 1000.0, 1000.0, done), [("ysp", "2026-12-23 03:00")])
        done["ysp"] = "2026-12-23 03:00"
        # 同一时刻不再重复；非选中时刻不触发
        self.assertEqual(_due_tasks(s, datetime(2026, 12, 23, 3, 1, 30), 1000.0, 1000.0, done), [])
        self.assertEqual(_due_tasks(s, datetime(2026, 12, 23, 4, 0), 1000.0, 1000.0, done), [])
        # 非整点时刻照样认：15:30 到点触发
        self.assertEqual(
            _due_tasks(s, datetime(2026, 12, 23, 15, 30, 20), 1000.0, 1000.0, done),
            [("ysp", "2026-12-23 15:30")],
        )
        # 第二天同一时刻再触发
        self.assertEqual(
            _due_tasks(s, datetime(2026, 12, 24, 3, 0), 1000.0, 1000.0, done),
            [("ysp", "2026-12-24 03:00")],
        )

    def test_catch_up_window(self):
        """到点那一拍正好在跑别的更新：晚一两分钟的那拍还能补上，超过窗口就不再补。"""
        s = self._settings(interval_hours=0, ysp_times=["02:00"], measure_times=[])
        self.assertEqual(_due_tasks(s, datetime(2026, 12, 23, 2, 0, 50), 1.0, 1.0, {}),
                         [("ysp", "2026-12-23 02:00")])
        self.assertEqual(_due_tasks(s, datetime(2026, 12, 23, 2, 1, 55), 1.0, 1.0, {}),
                         [("ysp", "2026-12-23 02:00")])
        self.assertEqual(_due_tasks(s, datetime(2026, 12, 23, 2, 2, 5), 1.0, 1.0, {}), [])
        self.assertEqual(_due_tasks(s, datetime(2026, 12, 23, 1, 59, 30), 1.0, 1.0, {}), [])

    def test_measure_time_due_and_off(self):
        now = datetime(2026, 12, 23, 2, 0, 10)
        s = self._settings(interval_hours=12, measure_times=["02:00"])
        self.assertEqual(_due_tasks(s, now, 10.0, 0.0, {}), [("measure", "2026-12-23 02:00")])
        self.assertEqual(_due_tasks(s, datetime(2026, 12, 23, 1, 59), 10.0, 0.0, {}), [])
        # 清空 = 关闭
        s2 = self._settings(interval_hours=12, measure_times=[])
        self.assertEqual(_due_tasks(s2, now, 10.0, 0.0, {}), [])
        # 没存过这一项：默认 02:00
        self.assertEqual(_due_tasks(self._settings(interval_hours=12), now, 10.0, 0.0, {}),
                         [("measure", "2026-12-23 02:00")])
        # 全局自动更新关掉、央视频也不独立：抽测不单独拉起更新
        s3 = self._settings(interval_hours=0, measure_times=["02:00"])
        self.assertEqual(_due_tasks(s3, now, 10.0, 0.0, {}), [])
        # 央视频独立时，即使全局关也照跑抽测
        s4 = self._settings(interval_hours=0, ysp_times=["03:00"], measure_times=["02:00"])
        self.assertEqual(_due_tasks(s4, now, 10.0, 0.0, {}), [("measure", "2026-12-23 02:00")])
        # 央视频模块被关掉：独立更新和抽测都不按点跑
        s5 = self._settings(
            interval_hours=12, ysp_times=["02:00"], measure_times=["02:00"], disabled_modules=["央视频"],
        )
        self.assertEqual(_due_tasks(s5, now, 10.0, 0.0, {}), [])

    def test_full_due_by_interval(self):
        s = self._settings(interval_hours=12, measure_times=[])
        now = datetime(2026, 12, 23, 9, 0)
        self.assertEqual(_due_tasks(s, now, 13 * 3600.0, 0.0, {}), [("full", "2026-12-23 09")])
        self.assertEqual(_due_tasks(s, now, 11.9 * 3600.0, 0.0, {}), [])


if __name__ == "__main__":
    unittest.main()
