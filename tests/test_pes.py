"""「聚合源-优选IP」采集器（iptvs.pes.im 扫描源池）单元测试。

不发真实网络请求：用假 HttpClient 按 URL 返回预设响应，锁住
  1) 4 类 host 的频道表解析；
  2) 测速/分辨率（m3u8 → 首分片，速率换算成 MB/s）；
  3) 每类按速率取前 N 个、min_speed 过滤；
  4) 整条 collect() 只输出入选 host 的流并打上源名；
  5) 默认关闭、面板开关控制 load_sources 是否注入。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from iptvhd import pes
from iptvhd.net import Response
from iptvhd.pipeline import load_sources
from iptvhd.settings import coerce_panel, display_module, load_settings


def _resp(url: str, status: int = 200, body: bytes = b"",
          mbps: float = 0.0, error: str = "") -> Response:
    r = Response(url=url, status=status, headers={}, body=body, error=error)
    if mbps > 0 and body:
        # speed_mbps = len*8 / (elapsed_ms/1000) / 1e6
        r.elapsed_ms = max(1, int(len(body) * 8 / (mbps * 1_000_000) * 1000))
    return r


class FakeClient:
    def __init__(self, routes: dict):
        self.routes = routes
        self.calls: list[str] = []

    def get(self, url, *, limit=0, headers=None, allow_redirect=True, deadline=None):
        self.calls.append(url)
        fn = self.routes.get(url)
        if fn is None:
            return _resp(url, 404, error="HTTP 404")
        return fn()


def _ts_body(n: int = 188 * 200) -> bytes:
    return b"\x47" + b"\x00" * (n - 1)


class TestFetchChannels(unittest.TestCase):
    def test_txiptv(self):
        payload = {"data": [
            {"name": "CCTV1 综合", "url": "/iptv/1.m3u8"},
            {"name": "CCTV5 体育", "url": "http://cdn.example/5.m3u8"},
            {"name": "", "url": "/bad.m3u8"},
            {"name": "带逗号", "url": "/a,b.m3u8"},
        ]}
        c = FakeClient({
            "http://h:1/iptv/live/1000.json?key=txiptv":
                lambda: _resp("", 200, json.dumps(payload).encode()),
        })
        ch, err = pes.fetch_channels(c, {"host": "h:1", "matchType": "txiptv"}, 2)
        self.assertEqual(err, "")
        self.assertEqual(ch, [
            ("CCTV1 综合", "http://h:1/iptv/1.m3u8"),
            ("CCTV5 体育", "http://cdn.example/5.m3u8"),
        ])

    def test_zhgxtv(self):
        body = "CCTV1,http://other.example/x.m3u8\n湖南卫视,/live/hn.m3u8\n坏行\n"
        c = FakeClient({
            "http://h:2/ZHGXTV/Public/json/live_interface.txt":
                lambda: _resp("", 200, body.encode("utf-8")),
        })
        ch, err = pes.fetch_channels(c, {"host": "h:2", "matchType": "zhgxtv"}, 2)
        self.assertEqual(err, "")
        self.assertEqual(ch, [
            ("CCTV1", "http://h:2/x.m3u8"),
            ("湖南卫视", "http://h:2/live/hn.m3u8"),
        ])

    def test_jsmpeg(self):
        payload = [{"name": "CCTV1", "key": "1"}, {"name": "湖南卫视", "key": "30"}]
        c = FakeClient({
            "http://h:3/streamer/list": lambda: _resp("", 200, json.dumps(payload).encode()),
        })
        ch, err = pes.fetch_channels(c, {"host": "h:3", "matchType": "jsmpeg"}, 2)
        self.assertEqual(err, "")
        self.assertEqual(ch, [
            ("CCTV1", "http://h:3/hls/1/index.m3u8"),
            ("湖南卫视", "http://h:3/hls/30/index.m3u8"),
        ])

    def test_hsmdtv_fixed_table(self):
        c = FakeClient({})
        ch, err = pes.fetch_channels(c, {"host": "h:4", "matchType": "hsmdtv"}, 2)
        self.assertEqual(err, "")
        self.assertEqual(len(ch), 40)
        self.assertEqual(ch[0], ("CCTV1", "http://h:4/newlive/live/hls/1/live.m3u8"))

    def test_unknown_type(self):
        ch, err = pes.fetch_channels(FakeClient({}), {"host": "h:5", "matchType": "xx"}, 2)
        self.assertEqual(ch, [])
        self.assertIn("未知类型", err)


class TestMeasure(unittest.TestCase):
    def test_media_playlist_speed_and_ts(self):
        seg = _ts_body(188 * 500)  # ~94KB，TS 同步字节开头
        routes = {
            "http://h/a.m3u8": lambda: _resp(
                "http://h/a.m3u8", 200, b"#EXTM3U\n#EXTINF:5,\nseg.ts\n"),
            "http://h/seg.ts": lambda: _resp("http://h/seg.ts", 200, seg, mbps=64.0),
        }
        m = pes.measure(FakeClient(routes), "http://h/a.m3u8", 2)
        self.assertTrue(m["ok"])
        self.assertEqual(m["bytes"], len(seg))
        self.assertAlmostEqual(m["speed"], 8.0, delta=0.6)
        self.assertEqual(m["err"], "")

    def test_master_playlist_follows_sub(self):
        routes = {
            "http://h/master.m3u8": lambda: _resp(
                "http://h/master.m3u8", 200,
                b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100\nlow/index.m3u8\n"),
            "http://h/low/index.m3u8": lambda: _resp(
                "http://h/low/index.m3u8", 200, b"#EXTM3U\n#EXTINF:5,\nseg.ts\n"),
            "http://h/low/seg.ts": lambda: _resp(
                "http://h/low/seg.ts", 200, _ts_body(), mbps=32.0),
        }
        m = pes.measure(FakeClient(routes), "http://h/master.m3u8", 2)
        self.assertTrue(m["ok"])
        self.assertAlmostEqual(m["speed"], 4.0, delta=0.2)

    def test_not_m3u8(self):
        routes = {"http://h/x.m3u8": lambda: _resp("http://h/x.m3u8", 200, b"hello")}
        m = pes.measure(FakeClient(routes), "http://h/x.m3u8", 2)
        self.assertFalse(m["ok"])
        self.assertIn("不是 m3u8", m["err"])


class TestSelectAndSample(unittest.TestCase):
    def test_select_top_per_type_and_min_speed(self):
        recs = [
            {"type": "txiptv", "host": "a", "ok": True, "speed": 2.0, "height": 1080},
            {"type": "txiptv", "host": "b", "ok": True, "speed": 8.0, "height": 1080},
            {"type": "txiptv", "host": "c", "ok": True, "speed": 5.0, "height": 720},
            {"type": "txiptv", "host": "d", "ok": False, "speed": 99.0, "height": 1080},
            {"type": "jsmpeg", "host": "e", "ok": True, "speed": 3.0, "height": 1080},
        ]
        picked = pes.select_top(recs, top_n=2)
        self.assertEqual([r["host"] for r in picked], ["e", "b", "c"])
        picked2 = pes.select_top(recs, top_n=2, min_speed=4.0)
        self.assertEqual([r["host"] for r in picked2], ["b", "c"])
        picked3 = pes.select_top(recs, top_n=2, min_speed=6.0)
        self.assertEqual([r["host"] for r in picked3], ["b"])

    def test_sample_hosts_limits_per_type(self):
        results = []
        for mt in ("txiptv", "jsmpeg"):
            for i in range(10):
                results.append({"host": f"{mt}-{i}", "matchType": mt, "org": f"org{i % 3}"})
        results.append({"host": "x", "matchType": "unknown", "org": "o"})
        picked = pes.sample_hosts(results, per_type=4, seed=1)
        self.assertEqual(len(picked), 8)
        self.assertEqual(sum(1 for x in picked if x["matchType"] == "txiptv"), 4)
        self.assertEqual(sum(1 for x in picked if x["matchType"] == "jsmpeg"), 4)
        self.assertFalse(any(x["matchType"] == "unknown" for x in picked))


class TestPesCollector(unittest.TestCase):
    def test_collect_picks_fastest_and_returns_streams(self):
        root = {"results": [
            {"host": "fast:1", "matchType": "txiptv", "org": "联通"},
            {"host": "slow:1", "matchType": "txiptv", "org": "移动"},
            {"host": "dead:1", "matchType": "txiptv", "org": "电信"},
        ]}
        table = {"data": [
            {"name": "CCTV1", "url": "/1.m3u8"},
            {"name": "湖南卫视", "url": "/hn.m3u8"},
        ]}
        m3u8 = b"#EXTM3U\n#EXTINF:5,\nseg.ts\n"

        def host_routes(host, mbps):
            base = f"http://{host}"
            return {
                f"{base}/iptv/live/1000.json?key=txiptv":
                    lambda: _resp("", 200, json.dumps(table).encode()),
                f"{base}/1.m3u8": lambda: _resp(f"{base}/1.m3u8", 200, m3u8),
                f"{base}/hn.m3u8": lambda: _resp(f"{base}/hn.m3u8", 200, m3u8),
                f"{base}/seg.ts": lambda: _resp(f"{base}/seg.ts", 200, _ts_body(), mbps=mbps),
            }

        routes = {"https://iptvs.pes.im": lambda: _resp(
            "https://iptvs.pes.im", 200, json.dumps(root).encode())}
        routes.update(host_routes("fast:1", 64.0))   # 8 MB/s
        routes.update(host_routes("slow:1", 8.0))    # 1 MB/s
        # dead:1 不在 routes 里 → 404，不应入选

        fake = FakeClient(routes)
        with mock.patch.object(pes, "_screen_client", lambda client, timeout: fake):
            collector = pes.PesCollector(name="聚合源-优选IP", config={
                "top_n": 1, "scan_per_type": 5, "timeout": 1, "conc": 2,
            })
            streams = collector.collect(FakeClient(routes))

        self.assertEqual(len(streams), 2)
        self.assertEqual({s.raw_name for s in streams}, {"CCTV1", "湖南卫视"})
        self.assertTrue(all(s.source == "聚合源-优选IP" for s in streams))
        self.assertTrue(all(s.url.startswith("http://fast:1/") for s in streams))
        self.assertTrue(all(not s.custom for s in streams))

    def test_collect_raises_when_service_down(self):
        routes = {"https://iptvs.pes.im": lambda: _resp("", 502, error="HTTP 502")}
        collector = pes.PesCollector(name="聚合源-优选IP", config={})
        with self.assertRaises(RuntimeError):
            collector.collect(FakeClient(routes))

    def test_collect_raises_when_no_host_works(self):
        root = {"results": [{"host": "dead:1", "matchType": "jsmpeg", "org": "x"}]}
        routes = {"https://iptvs.pes.im": lambda: _resp(
            "https://iptvs.pes.im", 200, json.dumps(root).encode())}
        fake = FakeClient(routes)
        collector = pes.PesCollector(name="聚合源-优选IP", config={
            "top_n": 1, "scan_per_type": 2, "timeout": 1, "conc": 2,
        })
        with mock.patch.object(pes, "_screen_client", lambda client, timeout: fake):
            with self.assertRaises(RuntimeError):
                collector.collect(FakeClient(routes))


class TestPesSettings(unittest.TestCase):
    def _settings(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "config").mkdir()
        (root / "config" / "sources.toml").write_text(
            '[[source]]\nname = "源A"\ntype = "local"\npath = "a.txt"\nenabled = true\n',
            encoding="utf-8",
        )
        return load_settings(root)

    def test_default_off_not_injected(self):
        s = self._settings()
        self.assertFalse(s.pes_enabled)
        names = [x["name"] for x in load_sources(s)]
        self.assertNotIn("聚合源-优选IP", names)

    def test_enabled_injects_pes_source(self):
        s = self._settings()
        s.panel["pes_enabled"] = True
        sources = load_sources(s)
        item = next(x for x in sources if x["name"] == "聚合源-优选IP")
        self.assertEqual(item["type"], "pes")
        self.assertTrue(item["enabled"])
        self.assertEqual(item["top_n"], 3)
        self.assertEqual(item["scan_per_type"], 24)

    def test_module_disabled_does_not_inject(self):
        """「第三方聚合源」模块开关关着时，即使 pes_enabled 也不注入采集源。"""
        s = self._settings()
        s.panel["pes_enabled"] = True
        s.panel["disabled_modules"] = ["第三方聚合源"]
        names = [x["name"] for x in load_sources(s)]
        self.assertNotIn("聚合源-优选IP", names)

    def test_pes_maps_to_aggregate_module(self):
        self.assertEqual(display_module("聚合源-优选IP"), "第三方聚合源")

    def test_coerce_panel_pes_enabled(self):
        self.assertTrue(coerce_panel({"pes_enabled": "1"})["pes_enabled"])
        self.assertFalse(coerce_panel({"pes_enabled": "0"})["pes_enabled"])

    def test_registry_has_pes(self):
        from iptvhd.collectors import _full_registry

        self.assertIn("pes", _full_registry())


if __name__ == "__main__":
    unittest.main()
