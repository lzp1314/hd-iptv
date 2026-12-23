"""面板保存链路：没变的项不触发清缓存/联网/阻塞，节目单构建不持锁下载。

2026-12-23 用户反馈：点保存后按钮「保存中…」停很久才还原。根因两条：
1. 面板每页保存都会把整张表单交上来，服务端以前只看「key 在不在」——
   epg_source 每次都带，于是每次保存都 clear() 节目单 + 重新下载几兆的
   xmltv；region/isp 每次都带，每次都强制重新识别 + 拉本省清单。
2. Epg.build() 把下载和解析都放在 self._lock 里，慢下载（epg.pw 实测 25 秒
   以上）期间 clear()（也就是保存）只能干等锁；前端还把按钮的「保存中…」
   还原放在 await refresh() 之后，保存早就落盘了按钮却要等状态刷新完。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from iptvhd import epg as epg_mod
from iptvhd.service import State, make_handler
from iptvhd.settings import load_settings

XMLTV = """<?xml version="1.0" encoding="UTF-8"?>
<tv>
  <channel id="1"><display-name>CCTV-1 综合</display-name></channel>
  <programme channel="1" start="20261223120000 +0800" stop="20261223130000 +0800">
    <title>新闻30分</title>
  </programme>
</tv>
"""


def _panel_root(tmp: str) -> Path:
    root = Path(tmp)
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "output").mkdir(parents=True, exist_ok=True)
    (root / "config" / "panel.json").write_text(
        json.dumps(
            {"region": "hubei", "isp": "mobile", "epg_source": "https://epg.example/a.xml"},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return root


class TestSaveOnlyTouchesChanges(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = _panel_root(self.tmp.name)
        payload = json.dumps({"channels": [{"name": "CCTV-1"}]})
        for name in ("result.json", "latest.json"):
            (self.root / "output" / name).write_text(payload, encoding="utf-8")
        self.state = State(load_settings(self.root))

    def _seed_epg(self) -> None:
        epg = self.state.epg
        self.assertEqual(epg.source, "https://epg.example/a.xml")
        epg._mapping = {"CCTV-1": "1"}
        epg.channels = 1
        epg.built_at = time.time()
        epg.out.write_text("<tv/>", encoding="utf-8")
        epg.raw.write_text(XMLTV, encoding="utf-8")
        epg.map_file.write_text('{"CCTV-1": "1"}', encoding="utf-8")

    def test_unchanged_epg_source_keeps_epg_files(self):
        self._seed_epg()
        with mock.patch("iptvhd.service.threading.Thread") as th:
            self.state.apply_settings({"epg_source": "https://epg.example/a.xml"})
        self.assertFalse(th.called, "节目单源没变不该重建")
        self.assertTrue(self.state.epg.out.exists(), "没换源不该把生成的节目单删掉")
        self.assertEqual(self.state.epg.mapping(), {"CCTV-1": "1"})

    def test_changed_epg_source_clears_and_starts_rebuild(self):
        self._seed_epg()
        with mock.patch("iptvhd.service.threading.Thread") as th:
            self.state.apply_settings({"epg_source": "https://epg.example/b.xml"})
        self.assertFalse(self.state.epg.out.exists())
        self.assertEqual(self.state.epg.mapping(), {})
        self.assertEqual(self.state.epg.source, "https://epg.example/b.xml")
        self.assertTrue(th.called, "换了节目单源要重新拉")
        self.assertEqual(th.call_args.kwargs.get("target"), self.state._warm_epg)

    def test_unchanged_region_isp_does_not_redetect(self):
        with mock.patch("iptvhd.service.threading.Thread") as th:
            self.state.apply_settings({"region": "hubei", "isp": "mobile"})
        self.assertFalse(th.called, "省份 / 运营商没变不该重新识别")
        with mock.patch("iptvhd.service.threading.Thread") as th:
            self.state.apply_settings({"region": "hunan"})
        self.assertTrue(th.called)
        self.assertEqual(th.call_args.kwargs.get("target"), self.state._apply_region_change)

    def test_unchanged_warm_switches_do_not_rebuild_map(self):
        with mock.patch.object(State, "_refresh_warm_map") as warm:
            self.state.apply_settings({"warm_next": False, "main_exclude": []})
            self.assertFalse(warm.called)
            self.state.apply_settings({"main_exclude": ["咪咕视频"]})
            self.assertTrue(warm.called)

    def test_save_does_not_wait_for_slow_epg_download(self):
        self._seed_epg()

        def slow():
            time.sleep(2.0)
            return XMLTV

        with mock.patch.object(epg_mod.Epg, "_download", side_effect=slow):
            t = threading.Thread(target=lambda: self.state.epg.build(["CCTV-1"]), daemon=True)
            t.start()
            time.sleep(0.15)
            t0 = time.time()
            self.state.apply_settings(
                {"epg_source": "https://epg.example/a.xml", "play_mode": "direct"}
            )
            spent = time.time() - t0
            t.join(5)
        self.assertLess(spent, 0.5, "节目单在后台慢下载时，保存不该被它拖住")


class TestEpgBuildDoesNotBlock(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.epg = epg_mod.Epg(Path(self.tmp.name), "https://epg.example/a.xml")

    def test_clear_during_build_discards_result(self):
        started = threading.Event()
        release = threading.Event()

        def slow():
            started.set()
            release.wait(3)
            return XMLTV

        with mock.patch.object(self.epg, "_download", side_effect=slow):
            t = threading.Thread(target=lambda: self.epg.build(["CCTV-1"]), daemon=True)
            t.start()
            self.assertTrue(started.wait(2))
            t0 = time.time()
            self.epg.clear()                    # 不等待正在下载的构建
            self.assertLess(time.time() - t0, 0.5)
            release.set()
            t.join(3)
        self.assertEqual(self.epg.mapping(), {}, "clear 之后旧构建结果要作废")
        self.assertFalse(self.epg.out.exists())

    def test_second_build_returns_immediately(self):
        started = threading.Event()
        release = threading.Event()

        def slow():
            started.set()
            release.wait(3)
            return XMLTV

        with mock.patch.object(self.epg, "_download", side_effect=slow):
            t = threading.Thread(target=lambda: self.epg.build(["CCTV-1"]), daemon=True)
            t.start()
            self.assertTrue(started.wait(2))
            t0 = time.time()
            got = self.epg.build(["CCTV-1"])
            self.assertLess(time.time() - t0, 0.3, "已有构建在跑时不该排队等它")
            self.assertEqual(got, {})
            release.set()
            t.join(3)
        self.assertEqual(self.epg.mapping(), {"CCTV-1": "1"})


class TestSaveLogAndHttp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = _panel_root(self.tmp.name)
        (root / "output" / "result.json").write_text(
            json.dumps({"channels": []}), encoding="utf-8"
        )
        os.environ.pop("HDIPTV_SECRET", None)
        self.addCleanup(os.environ.pop, "HDIPTV_SECRET", None)
        self.settings = load_settings(root)
        self.state = State(self.settings)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.state))
        self.addCleanup(self.httpd.server_close)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def test_settings_log_only_records_submitted_keys(self):
        req = urllib.request.Request(
            self.base + "/api/settings",
            data=json.dumps({"play_mode": "direct"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            body = json.loads(r.read().decode("utf-8"))
        self.assertTrue(body.get("ok"))
        line = [x for x in self.state.logs if "[设置] 已更新" in x][-1]
        self.assertIn("play_mode=direct", line)
        self.assertNotIn("modules", line)
        self.assertLess(len(line), 400, "日志只记提交项，不该把整份 settings 塞进去")

    def test_settings_log_masks_secret(self):
        req = urllib.request.Request(
            self.base + "/api/settings",
            data=json.dumps({"secret": "abc123"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            r.read()
        line = [x for x in self.state.logs if "[设置] 已更新" in x][-1]
        self.assertIn("secret=***", line)
        self.assertNotIn("abc123", line)


if __name__ == "__main__":
    unittest.main()
