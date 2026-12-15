"""顶部统计卡与「我的频道」同源：按当前启用的模块 / 隐藏台实时过滤。

以前 /api/status 的频道、直播流来自上一轮报告的 channels_matched / published，
关掉一个模块后「我的频道」立刻变少，顶部数字却还是总数，直到下次更新源。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from iptvhd.service import State, make_handler
from iptvhd.settings import load_settings


def _row(name: str, group: str, grades: list[str]) -> dict:
    return {
        "name": name,
        "group": group,
        "streams": [
            {"url": f"http://example.invalid/{name}/{i}", "grade": g, "height": 1080}
            for i, g in enumerate(grades)
        ],
    }


class TestFilteredStats(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        (self.root / "output").mkdir()
        os.environ.pop("HDIPTV_SECRET", None)
        self.addCleanup(os.environ.pop, "HDIPTV_SECRET", None)
        self.settings = load_settings(self.root)
        # 上一轮生成的完整结果：运营商 1 台 + 咪咕 2 台（3 条流）+ 央视频 1 台 = 4 台 5 条
        result = {
            "generated_at": "2026-12-15 23:00:00",
            "report": {"channels_matched": 4, "published": 4},
            "channels": [
                _row("CCTV-1", "运营商官方源", ["1080P"]),
                _row("咪咕1", "咪咕视频", ["1080P", "720P"]),
                _row("咪咕2", "咪咕视频", ["1080P"]),
                _row("CCTV-2", "央视频", ["1080P"]),
            ],
        }
        (self.settings.data_dir / "latest.json").write_text(
            json.dumps(result, ensure_ascii=False), encoding="utf-8"
        )
        self.state = State(self.settings)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.state))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def _get(self, path: str) -> dict:
        with urllib.request.urlopen(self.base + path, timeout=5) as r:
            return json.loads(r.read().decode("utf-8"))

    def test_stats_match_channels_and_filter_disabled_module(self):
        d = self._get("/api/status")
        st = d["stats"]
        self.assertEqual(st["channels"], 4)
        self.assertEqual(st["streams"], 5)
        self.assertEqual(st["grades"], {"1080P": 4, "720P": 1})
        self.assertEqual(len(self._get("/api/channels")["channels"]), 4)

        # 关掉咪咕模块：不触发更新，顶部统计立刻和「我的频道」一起变成 2 台 2 条
        self.state.settings.panel["disabled_modules"] = ["咪咕视频"]
        d2 = self._get("/api/status")
        st2 = d2["stats"]
        self.assertEqual(st2["channels"], 2)
        self.assertEqual(st2["streams"], 2)
        self.assertEqual(st2["grades"], {"1080P": 2})
        rows = self._get("/api/channels")["channels"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(sum(len(r["streams"]) for r in rows), st2["streams"])
        # 原始报告不动，仍保留上一轮生成时的数
        self.assertEqual(d2["report"]["channels_matched"], 4)

    def test_hidden_channel_excluded_from_stats(self):
        self.state.settings.panel["hidden"] = ["CCTV-1"]
        st = self._get("/api/status")["stats"]
        self.assertEqual(st["channels"], 3)
        self.assertEqual(st["streams"], 4)

    def test_frontend_uses_stats_for_header_and_overview(self):
        js = (Path(__file__).resolve().parent.parent / "web" / "app.js").read_text(
            encoding="utf-8"
        )
        self.assertIn('const st = d.stats || {};', js)
        self.assertIn('$("statChannels").textContent = `${liveChannels}`', js)
        self.assertIn("function gradeText(counts)", js)


if __name__ == "__main__":
    unittest.main()
