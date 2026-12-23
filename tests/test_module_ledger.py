"""分模块台账 / 有序探测 / 日志分区 / 央视频抽测回退 的测试。

对应 v0.11.29：以前所有模块的流混在一起探测、共用一个预算，日志平铺一条队列，
大源会把小源挤掉还统一记成「探测超时」。现在每个展示模块有自己的台账与预算，
日志按模块分区，互不挤压。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from iptvhd import ysp
from iptvhd.generators import YangshipinCollector
from iptvhd.models import Stream
from iptvhd.net import HttpClient
from iptvhd.pipeline import (
    _filter_reason,
    _log_module_summary,
    _module_probe_budgets,
    _order_modules,
    _probe_by_module,
    _probe_candidates,
    _probe_reason,
    run_update,
)
from iptvhd.service import _log_sections, _module_catalog, _module_tag_of
from iptvhd.settings import Settings, load_settings


def _probe_settings(**probe) -> Settings:
    data = {
        "probe": {
            "concurrency": 48,
            "timeout": 15,
            "budget": 210,
            "module_floor": 60,
            **probe,
        }
    }
    return Settings(root=Path("."), data=data)


class ModuleOrderTest(unittest.TestCase):
    def test_builtin_order_then_others(self):
        got = _order_modules(["补充源-联通IPTV", "咪咕视频", "第三方聚合源", "央视频", "湖北移动源", "补充源-联通IPTV"])
        self.assertEqual(
            got, ["湖北移动源", "央视频", "咪咕视频", "第三方聚合源", "补充源-联通IPTV"],
            "内置模块按固定顺序在前，其余保持出现顺序且去重",
        )


class ProbeBudgetTest(unittest.TestCase):
    def test_needs_when_budget_is_enough(self):
        s = _probe_settings(budget=900)
        got = _module_probe_budgets({"第三方聚合源": 480, "补充源": 10}, s)
        self.assertEqual(got, {"第三方聚合源": 150.0, "补充源": 60.0})

    def test_small_module_keeps_floor_when_budget_tight(self):
        s = _probe_settings(budget=210)
        got = _module_probe_budgets({"第三方聚合源": 1600, "补充源": 37}, s)
        # 1600 条理论要 34 批 * 15s = 510s，全局只有 210s：大源按比例缩，
        # 小源仍保底 60s（37 条 48 并发一批 15s 就够），总和不超过全局预算
        self.assertGreaterEqual(got["补充源"], 60.0 - 1e-6)
        self.assertGreaterEqual(got["第三方聚合源"], 60.0 - 1e-6)
        self.assertLessEqual(sum(got.values()), 210.0 + 1e-6)

    def test_zero_budget_marks_truncated_without_request(self):
        s = _probe_settings()
        rows = [Stream(url="http://x/1.m3u8", channel="A"), Stream(url="http://x/2.m3u8", channel="B")]
        logs: list[str] = []
        with mock.patch("iptvhd.pipeline.probe_many", side_effect=AssertionError("不该发请求")):
            _probe_candidates(rows, None, s, logs.append, module="补充源", budget=0.0)
        self.assertTrue(all(not r.ok and r.error == "预算截断" for r in rows))
        self.assertTrue(any("[探测·补充源] 预算已用完" in line for line in logs))

    def test_probe_by_module_isolates_budgets_and_order(self):
        s = _probe_settings(budget=300)
        streams = [Stream(url=f"http://x/{i}.m3u8", source="聚合源-多线路") for i in range(200)]
        streams += [Stream(url=f"http://y/{i}.m3u8", source="我的自定义源") for i in range(5)]
        streams += [Stream(url="http://z/1.m3u8", source="综合频道")]
        streams += [Stream(url="http://o/1.m3u8", source="运营商官方源", trusted=True)]
        calls: list[tuple] = []

        def fake(rows, client, settings, log, *, module="", budget=None, concurrency=None, priority=None):
            calls.append((module, len(rows), budget))

        with mock.patch("iptvhd.pipeline._probe_candidates", side_effect=fake):
            _probe_by_module(
                streams, None, s, lambda _m: None,
                ["我的自定义源", "第三方聚合源", "央视频", "湖北移动源"], {},
            )

        self.assertEqual(
            [c[0] for c in calls],
            ["湖北移动源", "央视频", "第三方聚合源", "我的自定义源"],
            "探测顺序按模块固定顺序，后台串行逐个跑",
        )
        by = {c[0]: c for c in calls}
        self.assertIsNone(by["湖北移动源"][2], "只有串行慢探的模块不占并发预算")
        self.assertEqual(by["央视频"][2], 60.0, "1 条的小模块也拿保底 60s")
        self.assertEqual(by["第三方聚合源"][2], 360.0, "聚合源预算取保底 360s（agg_probe_budget）")
        self.assertEqual(by["我的自定义源"][2], 60.0, "5 条的小模块拿保底 60s")

    def test_probe_reason_classification(self):
        self.assertEqual(_probe_reason("预算截断"), "预算截断")
        self.assertEqual(_probe_reason("探测超时"), "探测超时")
        self.assertEqual(_probe_reason("HTTP 403"), "HTTP 403")
        self.assertEqual(_probe_reason("响应不是 m3u8 清单"), "非 m3u8 清单")
        self.assertEqual(_probe_reason("同一个地址被多个台共用（广告/占位源）"), "广告/占位源")
        self.assertEqual(_probe_reason(""), "未知")


class ModuleLedgerRunTest(unittest.TestCase):
    def _make_project(self, root: Path) -> None:
        (root / "config").mkdir(parents=True, exist_ok=True)
        (root / "config" / "config.toml").write_text(
            """
[app]
data_dir = "output"

[update]
interval_hours = 0
run_on_start = false

[probe]
enabled = false
allow_unknown_resolution = true
max_per_channel = 3
""",
            encoding="utf-8",
        )
        (root / "config" / "channels.txt").write_text(
            "演示,#genre#\nCCTV-1\n湖南卫视\n我的台\n", encoding="utf-8"
        )
        (root / "config" / "a.txt").write_text(
            "CCTV-1,http://127.0.0.1:9/cctv1.m3u8\n"
            "湖南卫视,http://127.0.0.1:9/hnws.m3u8\n"
            "CCTV-1,http://127.0.0.1:9/cctv1.m3u8\n",
            encoding="utf-8",
        )
        (root / "config" / "b.txt").write_text(
            "CCTV-1,http://127.0.0.1:9/cctv1.m3u8\n"
            "我的台,http://127.0.0.1:9/mine.m3u8\n",
            encoding="utf-8",
        )
        # 带上「新版源模板」与「公开源已处理」标记，避免 run_update 里的升级逻辑
        # 把这份测试用 sources.toml 当成出厂旧模板整份替换掉
        # 运营商官方源  # hd-iptv: public-sources-v1
        (root / "config" / "sources.toml").write_text(
            """
# 运营商官方源
# hd-iptv: public-sources-v1

[[source]]
name = "聚合源-多线路"
type = "local"
path = "config/a.txt"
enabled = true

[[source]]
name = "我的本地源"
type = "local"
path = "config/b.txt"
enabled = true
""",
            encoding="utf-8",
        )

    def test_report_modules_and_summary_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_project(root)
            settings = load_settings(root)
            logs: list[str] = []
            report = run_update(settings, log=logs.append)

            self.assertEqual([m["name"] for m in report.modules], ["第三方聚合源", "我的本地源"])
            agg = report.modules[0]
            self.assertEqual(agg["collected"], 3)
            self.assertEqual(agg["deduped"], 2)
            self.assertEqual(agg["duplicates"], 1)
            self.assertEqual(agg["probed"], 2)
            self.assertEqual(agg["probe_ok"], 2)
            self.assertEqual(agg["alive"], 2)
            self.assertEqual(agg["channels"], 2)
            self.assertEqual([c["name"] for c in agg["collectors"]], ["聚合源-多线路"])

            mine = report.modules[1]
            self.assertEqual(mine["collected"], 2)
            self.assertEqual(mine["deduped"], 1, "与前面模块重复的同一地址被全局去重")
            self.assertEqual(mine["duplicates"], 1)
            self.assertEqual(mine["alive"], 1)
            self.assertEqual(mine["channels"], 1)

            # 写入 result.json 的 report 也带 modules
            self.assertIn("modules", report.as_dict())

            # 日志：采集/汇总带模块标记
            self.assertTrue(any("[采集·第三方聚合源] 聚合源-多线路" in x for x in logs))
            self.assertTrue(any("[汇总·第三方聚合源]" in x and "去重后 2（重复 1）" in x for x in logs))
            self.assertTrue(any("[汇总·我的本地源]" in x for x in logs))

            # 面板模块目录里也能拿到台账
            result = {"report": {"modules": report.modules}}
            catalog = _module_catalog(settings, result)
            agg_card = next(m for m in catalog["builtins"] if m["name"] == "第三方聚合源")
            self.assertEqual(agg_card["ledger"]["alive"], 2)

    def test_filter_reason_and_log_summary_helpers(self):
        s = _probe_settings()
        s.data["probe"].update({"min_height": 720, "max_height": 1080, "allow_unknown_resolution": False})
        low = Stream(url="http://x/a.m3u8", channel="A", ok=True, height=360)
        self.assertIn("画质低于", _filter_reason(low, s))
        unknown = Stream(url="http://x/b.m3u8", channel="B", ok=True)
        self.assertEqual(_filter_reason(unknown, s), "画质未知")
        good = Stream(url="http://x/c.m3u8", channel="C", ok=True, height=1080)
        self.assertEqual(_filter_reason(good, s), "")

        lines: list[str] = []
        _log_module_summary(
            {
                "name": "第三方聚合源", "collected": 10, "deduped": 9, "duplicates": 1,
                "probed": 9, "probe_ok": 5, "alive": 4, "channels": 2,
                "dropped_probe": {"预算截断": 3, "探测超时": 1},
                "dropped_filter": {"速率不达标": 1},
                "errors": ["某个源：连不上"],
            },
            lines.append,
        )
        text = lines[0]
        self.assertIn("[汇总·第三方聚合源]", text)
        self.assertIn("预算截断 3", text)
        self.assertIn("速率不达标 1", text)
        self.assertIn("错误 1 条", text)


class LogSectionTest(unittest.TestCase):
    NAMES = ["湖北移动源", "央视频", "咪咕视频", "第三方聚合源", "补充源-联通IPTV"]

    def test_tag_of_lines(self):
        names = set(self.NAMES)
        self.assertEqual(_module_tag_of("[18:00:01] [采集·第三方聚合源] A → 10 条", names), "第三方聚合源")
        self.assertEqual(_module_tag_of("[18:00:02] [探测·第三方聚合源] 1/10", names), "第三方聚合源")
        self.assertEqual(_module_tag_of("[18:00:03] [汇总·补充源-联通IPTV] ...", names), "补充源-联通IPTV")
        self.assertEqual(_module_tag_of("[18:00:04] [咪咕] 换票失败", names), "咪咕视频", "旧短标签归到展示模块")
        self.assertEqual(_module_tag_of("[18:00:05] [过滤] 可用 5 条", names), "")
        self.assertEqual(_module_tag_of("[18:00:06] [网络] 检测到 湖北", names), "")

    def test_per_module_retention(self):
        lines = [
            "[18:00:01] [采集·第三方聚合源] A → 10 条",
            "[18:00:02] [探测·第三方聚合源] 1/10",
            "[18:00:03] [探测·第三方聚合源] 2/10",
            "[18:00:04] [探测·央视频] 开始",
            "[18:00:05] [过滤] 可用 5 条",
            "[18:00:06] [咪咕] 换票失败",
        ]
        sec = _log_sections(lines, self.NAMES, per_module=2)
        self.assertEqual(len(sec["modules"]["第三方聚合源"]), 2)
        self.assertEqual(sec["modules"]["第三方聚合源"][-1], lines[2], "保留该模块最近 2 条，不被其它模块挤掉")
        self.assertEqual(sec["modules"]["央视频"], [lines[3]])
        self.assertEqual(sec["modules"]["咪咕视频"], [lines[5]])
        self.assertEqual(sec["global"], [lines[4]])
        self.assertEqual(sec["all"], lines)


class YangshipinFallbackTest(unittest.TestCase):
    def test_resolve_failure_falls_back_to_playlist_only(self):
        """抽测轮换地址全失败时不能把整组台清空：退回只登记频道名（播放时现换）。"""
        col = YangshipinCollector(
            name="综合频道", config={"resolve": True, "channels": ["cctv1", "hnws"]}
        )
        with mock.patch.object(ysp, "resolve", side_effect=RuntimeError("403 限流")):
            streams = col.collect(HttpClient(user_agent="okhttp", timeout=2, retries=0))
        self.assertEqual(len(streams), 2, "两个台都必须还在")
        self.assertTrue(all(s.slug and not s.url and s.playlist_only and s.ok for s in streams))
        self.assertTrue(any("退回只登记频道名" in n for n in col.notes))
