"""飞牛影视台标开关：公网直链的验证、缓存与回退。

核心约束只有一条：**写进 m3u 的直链必须已经验证过有图**。验证不过的台
一律回退本机 ``/logo/``——宁可灰着，也不能写一条 404 出去。
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from iptvhd import settings as settings_mod
from iptvhd import writers
from iptvhd.models import Channel, Stream
from iptvhd.remote_logo import RemoteLogos, variants


class TestVariants(unittest.TestCase):
    def test_cctv_dash_removed(self):
        """CCTV-6 在图床上是 CCTV6.png，原名查不到——这是实测踩过的。"""
        self.assertIn("CCTV6", variants("CCTV-6"))
        self.assertEqual(variants("CCTV-6")[0], "CCTV-6")   # 原名仍排第一

    def test_trailing_underscore(self):
        self.assertIn("湖北影视", variants("湖北影视_"))

    def test_alias(self):
        self.assertIn("CETV1", variants("中国教育1"))

    def test_cctv_prefix_stripped_for_paid_channels(self):
        """央视频付费频道带 CCTV 前缀，图床上没有：CCTV风云剧场 -> 风云剧场.png"""
        self.assertIn("风云剧场", variants("CCTV风云剧场"))
        self.assertIn("兵器科技", variants("CCTV兵器科技"))
        self.assertIn("风云剧场", variants("CCTV 风云剧场"))     # 中间带空格

    def test_cctv_prefix_not_stripped_for_numbers(self):
        """CCTV-1 去掉前缀只剩「1」，纯数字没有意义，不该白打请求。"""
        self.assertNotIn("1", variants("CCTV-1"))

    def test_channel_suffix_stripped(self):
        """国学频道在图床上是 国学.png"""
        self.assertIn("国学", variants("国学频道"))

    def test_cgtn_alias(self):
        self.assertIn("CGTN西语", variants("CGTN 西班牙语"))
        self.assertIn("CGTN阿语", variants("CGTN 阿拉伯语"))

    def test_kaku_alias(self):
        self.assertIn("卡酷少儿", variants("北京卡酷少儿"))

    def test_empty(self):
        self.assertEqual(variants(""), [])
        self.assertEqual(variants("   "), [])

    def test_dedup(self):
        out = variants("CCTV-6")
        self.assertEqual(len(out), len(set(out)))


class TestCache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = Path(self.tmp.name) / "logo_remote.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_miss_returns_empty(self):
        rl = RemoteLogos(self.file)
        self.assertEqual(rl.cached("CCTV-1"), "")

    def test_hit_survives_reload(self):
        rl = RemoteLogos(self.file)
        rl._map["CCTV-1"] = ("https://jsd.example/tv/CCTV1.png", time.time())
        rl._save()
        again = RemoteLogos(self.file)
        self.assertEqual(again.cached("CCTV-1"), "https://jsd.example/tv/CCTV1.png")

    def test_empty_result_is_cached_not_retried(self):
        """验证过「没图」也要记住，否则每次拉订阅都重新打一遍图床。"""
        rl = RemoteLogos(self.file)
        rl._map["某地方台"] = ("", time.time())
        rl._save()
        self.assertEqual(RemoteLogos(self.file).cached("某地方台"), "")

    def test_expired_hit_returns_empty(self):
        rl = RemoteLogos(self.file)
        rl._map["CCTV-1"] = ("https://x/1.png", time.time() - 8 * 86400)
        self.assertEqual(rl.cached("CCTV-1"), "")

    def test_expired_miss_returns_empty(self):
        rl = RemoteLogos(self.file)
        rl._map["某台"] = ("", time.time() - 2 * 86400)
        self.assertEqual(rl.cached("某台"), "")

    def test_corrupt_file_is_ignored(self):
        self.file.write_text("{not json", encoding="utf-8")
        rl = RemoteLogos(self.file)          # 不能抛
        self.assertEqual(rl.cached("CCTV-1"), "")

    def test_old_string_format_loads(self):
        self.file.write_text(json.dumps({"map": {"CCTV-1": "https://x/1.png"}}),
                             encoding="utf-8")
        self.assertEqual(RemoteLogos(self.file).cached("CCTV-1"), "https://x/1.png")

    def test_stats(self):
        rl = RemoteLogos(self.file)
        rl._map["A"] = ("https://x/a.png", time.time())
        rl._map["B"] = ("", time.time())
        st = rl.stats()
        self.assertEqual(st["ready"], 1)
        self.assertEqual(st["empty"], 1)
        self.assertFalse(st["busy"])


class TestWarmQueue(unittest.TestCase):
    """预热队列：正在跑的时候新加的台不能丢（第一版就丢过）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = Path(self.tmp.name) / "logo_remote.json"
        self.rl: RemoteLogos | None = None

    def tearDown(self):
        # 后台线程可能还在写盘：等它收工再删目录，否则 Windows 上
        # TemporaryDirectory 会报「目录不是空的」。
        rl = self.rl
        if rl is not None:
            deadline = time.time() + 5
            while time.time() < deadline and rl.stats().get("busy"):
                time.sleep(0.02)
        self.tmp.cleanup()

    def test_all_queued_names_eventually_resolved(self):
        rl = RemoteLogos(self.file, workers=2)
        self.rl = rl
        done: list[str] = []

        def fake(name: str) -> str:
            time.sleep(0.01)
            return f"https://x/{name}.png"

        rl._probe_one = lambda name: (done.append(name), fake(name))[1]  # type: ignore[assignment]
        rl.warm(["A", "B"])
        rl.warm(["C", "D"])          # 第一批还在跑时追加
        # 等四台都写进缓存，而不是只看「探测开始了」——最后一个批次
        # 开始探测和写入缓存之间有一小段间隔。
        deadline = time.time() + 5
        while time.time() < deadline and len([n for n in "ABCD" if rl.cached(n)]) < 4:
            time.sleep(0.02)
        self.assertEqual(sorted(done), ["A", "B", "C", "D"])
        self.assertEqual(rl.cached("C"), "https://x/C.png")

    def test_already_cached_not_requeued(self):
        rl = RemoteLogos(self.file)
        self.rl = rl
        rl._map["CCTV-1"] = ("https://x/1.png", time.time())
        rl._probe_one = lambda name: self.fail("已缓存的台不该再验证")  # type: ignore[assignment]
        rl.warm(["CCTV-1"])
        time.sleep(0.05)


class TestRenderLogo(unittest.TestCase):
    def _ch(self, name: str = "CCTV-6") -> Channel:
        return Channel(name, "央视", streams=[Stream(url="http://x/1.m3u8")])

    def test_remote_wins_over_local(self):
        text, _ = writers.render_m3u(
            [self._ch()], logo_base="http://192.168.1.5:9797/logo",
            logo_remote={"CCTV-6": "https://jsd.example/tv/CCTV6.png"},
        )
        self.assertIn("https://jsd.example/tv/CCTV6.png", text)
        self.assertNotIn("192.168.1.5", text)

    def test_unverified_falls_back_to_local(self):
        """没验证过的台必须回退本机地址，绝不能写出半截或空地址。"""
        text, _ = writers.render_m3u(
            [self._ch()], logo_base="http://192.168.1.5:9797/logo",
            logo_remote={},
        )
        self.assertIn("http://192.168.1.5:9797/logo/CCTV-6.png", text)

    def test_default_unchanged(self):
        """不传 logo_remote 时，输出必须和以前完全一致。"""
        a, _ = writers.render_m3u([self._ch()], logo_base="http://h/logo")
        b, _ = writers.render_m3u([self._ch()], logo_base="http://h/logo", logo_remote=None)
        self.assertEqual(a, b)


class TestProbeShortCircuit(unittest.TestCase):
    """三家镜像同属一个仓库：全 404 就不该再打另外两家。

    不短路的话每个没图的台要打 18 次请求，173 个台预热 170 秒；
    短路后最多 6 次。这条测试用假 opener 数请求次数。
    """

    def setUp(self):
        import urllib.error
        import urllib.request

        self.urllib = urllib.request
        self.err = urllib.error
        self.orig = urllib.request.urlopen
        self.calls: list[str] = []

    def tearDown(self):
        self.urllib.urlopen = self.orig

    def _install(self, code: int):
        calls = self.calls
        err = self.err

        def fake(request, timeout=None):       # noqa: ARG001
            calls.append(request.full_url)
            raise err.HTTPError(request.full_url, code, "x", {}, None)

        self.urllib.urlopen = fake

    def test_all_404_stops_after_first_mirror(self):
        from iptvhd.remote_logo import MIRRORS, probe

        self._install(404)
        self.assertEqual(probe("不存在的台"), "")
        # 只在第一家镜像上试过（变体最多 6 种），没有扩散到 3 家 × 6 种
        hosts = {u.split("/")[2] for u in self.calls}
        self.assertEqual(len(hosts), 1, f"不该换镜像，实际打了 {hosts}")
        self.assertLessEqual(len(self.calls), 6)

    def test_network_error_does_try_next_mirror(self):
        import urllib.error

        from iptvhd.remote_logo import MIRRORS, probe

        calls = self.calls

        def fake(request, timeout=None):       # noqa: ARG001
            calls.append(request.full_url)
            raise urllib.error.URLError("boom")

        self.urllib.urlopen = fake
        self.assertEqual(probe("某台"), "")
        hosts = {u.split("/")[2] for u in calls}
        self.assertGreater(len(hosts), 1, "网络级失败应该换下一家镜像")
        self.assertEqual(len(hosts), len({m.split("/")[2] for m in MIRRORS}))


class TestSetting(unittest.TestCase):
    def test_coerce_bool(self):
        self.assertIs(settings_mod.coerce_panel({"fly_logo": True})["fly_logo"], True)
        self.assertIs(settings_mod.coerce_panel({"fly_logo": "1"})["fly_logo"], True)
        self.assertIs(settings_mod.coerce_panel({"fly_logo": False})["fly_logo"], False)
        self.assertIs(settings_mod.coerce_panel({"fly_logo": "0"})["fly_logo"], False)


if __name__ == "__main__":
    unittest.main()
