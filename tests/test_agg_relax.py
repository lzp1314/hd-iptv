"""第三方聚合源放宽门槛 / 优先探模板台 / 多留备用线（v0.11.37）。"""
from __future__ import annotations

import unittest
from pathlib import Path
from unittest import mock

from iptvhd.models import Stream
from iptvhd.pipeline import (
    _filter_reason,
    _module_channels,
    _probe_by_module,
    _probe_candidates,
)
from iptvhd.settings import Settings


def _settings(**probe) -> Settings:
    data = {
        "probe": {
            "concurrency": 24,
            "timeout": 15,
            "budget": 210,
            "module_floor": 60,
            "min_height": 720,
            "min_speed_mbps": 0.8,
            "allow_unknown_resolution": False,
            "speed_ratio": 0.7,
            **probe,
        }
    }
    return Settings(root=Path("."), data=data)


def _stream(source="聚合源-多线路", height=1080, speed=2.0, ok=True, name="CCTV-1", url="http://x/1.m3u8"):
    return Stream(
        url=url, raw_name=name, channel=name, source=source,
        height=height, speed_mbps=speed, ok=ok,
    )


class AggFilterTest(unittest.TestCase):
    def test_agg_allows_unknown_resolution_and_low_quality(self):
        s = _settings()
        # 聚合源：分辨率未知放行；480P 放行；官方源仍按全局门槛被挡
        self.assertEqual(_filter_reason(_stream(height=0, speed=1.0), s), "")
        self.assertEqual(_filter_reason(_stream(height=480, speed=0.5), s), "")
        self.assertEqual(_filter_reason(_stream(source="运营商官方源", height=0, speed=1.0), s), "画质未知")
        self.assertEqual(_filter_reason(_stream(source="运营商官方源", height=480, speed=0.5), s), "画质低于 720P")

    def test_agg_low_speed_threshold_is_lower_than_global(self):
        s = _settings()
        # 1080P 聚合源门槛 = max(0.3, 4*0.35) = 1.4 Mbps；1.5 放行、1.2 挡掉
        self.assertEqual(_filter_reason(_stream(height=1080, speed=1.5), s), "")
        self.assertEqual(_filter_reason(_stream(height=1080, speed=1.2), s), "速率不达标")
        # 同样的 1080P @ 1.5 Mbps 在官方源上被全局门槛（2.8）挡掉
        self.assertEqual(_filter_reason(_stream(source="运营商官方源", height=1080, speed=1.5), s), "速率不达标")
        # 720P 聚合源门槛 = max(0.3, 2*0.35) = 0.7 Mbps
        self.assertEqual(_filter_reason(_stream(height=720, speed=0.8), s), "")
        self.assertEqual(_filter_reason(_stream(height=720, speed=0.5), s), "速率不达标")

    def test_agg_still_drops_too_low_quality_and_too_slow(self):
        s = _settings()
        self.assertEqual(_filter_reason(_stream(height=360, speed=2.0), s), "画质低于 480P")
        self.assertEqual(_filter_reason(_stream(height=720, speed=0.2), s), "速率不达标")
        self.assertEqual(_filter_reason(_stream(ok=False, height=1080, speed=9.0), s), "探测未通过")

    def test_thresholds_can_be_overridden_by_config(self):
        s = _settings(agg_min_height=360, agg_min_speed_mbps=0.1, agg_speed_ratio=0.2)
        self.assertEqual(_filter_reason(_stream(height=360, speed=0.5), s), "")
        self.assertEqual(_filter_reason(_stream(height=1080, speed=0.9), s), "")


class AggProbePriorityTest(unittest.TestCase):
    def test_template_channels_probed_first_with_agg_concurrency(self):
        s = _settings()
        rows = [
            _stream(name="购物台", url="http://x/1.m3u8"),
            _stream(name="地方台", url="http://x/2.m3u8"),
            _stream(name="CCTV-1", url="http://x/3.m3u8"),
            _stream(name="湖南卫视", url="http://x/4.m3u8"),
        ]
        seen: list[list[str]] = []

        def fake_many(streams, client, **kw):
            seen.append([x.channel for x in streams])
            self.assertEqual(kw["concurrency"], s.agg_concurrency)

        with mock.patch("iptvhd.pipeline.probe_many", side_effect=fake_many):
            _probe_candidates(
                rows, None, s, lambda _m: None, module="第三方聚合源",
                budget=60.0, concurrency=s.agg_concurrency,
                priority={"CCTV-1", "湖南卫视"},
            )
        # 模板里的央视 / 卫视先探，其它台排后面；同组内保持采集顺序
        self.assertEqual(seen[0], ["CCTV-1", "湖南卫视", "购物台", "地方台"])

    def test_probe_by_module_passes_agg_priority_and_budget(self):
        s = _settings()
        stream_rows = [
            _stream(source="聚合源-多线路", name="购物台", url="http://x/1.m3u8"),
            _stream(source="聚合源-多线路", name="CCTV-1", url="http://x/2.m3u8"),
            _stream(source="综合频道", name="CCTV-1", url="", height=0, speed=0),
        ]
        calls: dict[str, dict] = {}

        def fake(rows, client, settings, log, *, module="", budget=None, concurrency=None, priority=None):
            calls[module] = {
                "n": len(rows),
                "budget": budget,
                "conc": concurrency,
                "priority": set(priority) if priority else set(),
                "order": [x.channel for x in rows],
            }

        with mock.patch("iptvhd.pipeline._probe_candidates", side_effect=fake):
            _probe_by_module(
                stream_rows, None, s, lambda _m: None,
                ["第三方聚合源", "央视频"], {}, priority={"CCTV-1"},
            )
        agg = calls["第三方聚合源"]
        self.assertEqual(agg["budget"], 360.0)        # 聚合源预算保底 360s
        self.assertEqual(agg["conc"], s.agg_concurrency)
        self.assertEqual(agg["priority"], {"CCTV-1"})
        # 其它模块不拿聚合源的特殊 concurrency（None = 用全局）
        self.assertIsNone(calls["央视频"]["conc"])
        self.assertEqual(calls["央视频"]["priority"], set())


class AggChannelLimitTest(unittest.TestCase):
    def test_agg_keeps_more_backup_lines_than_other_modules(self):
        s = _settings()
        rows = [
            _stream(source="聚合源-多线路", name="CCTV-1", url=f"http://a/{i}.m3u8", speed=3 - i * 0.1)
            for i in range(8)
        ]
        rows += [
            _stream(source="运营商官方源", name="CCTV-1", url=f"http://b/{i}.m3u8", speed=3 - i * 0.1)
            for i in range(8)
        ]
        channels = _module_channels(
            rows, s.max_per_channel, lambda _m: None, template=None,
            agg_max_streams=s.agg_max_per_channel,
        )
        by = {c.group: c for c in channels}
        self.assertEqual(len(by["第三方聚合源"].streams), 6)   # agg_max_per_channel
        self.assertEqual(len(by["湖北移动源"].streams), 4)     # 全局 max_per_channel

    def test_non_template_channel_in_agg_is_kept(self):
        rows = [
            _stream(source="聚合源-多线路", name="CCTV-1", url="http://a/1.m3u8"),
            _stream(source="聚合源-多线路", name="某地方台", url="http://a/2.m3u8"),
        ]
        channels = _module_channels(rows, 4, lambda _m: None, template=None)
        names = {c.name for c in channels if c.group == "第三方聚合源"}
        self.assertEqual(names, {"CCTV-1", "某地方台"})


if __name__ == "__main__":
    unittest.main()
