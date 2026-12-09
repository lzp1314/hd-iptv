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
from iptvhd import remote_logo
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

    def test_old_cache_format_discarded(self):
        """旧格式/旧版本的缓存一律不认：里面的地址可能已经会 301 跳走，
        留着就是「验证过但全是灰块」，而且要留七天。"""
        self.file.write_text(json.dumps({"map": {"CCTV-1": "https://x/1.png"}}),
                             encoding="utf-8")
        self.assertEqual(RemoteLogos(self.file).cached("CCTV-1"), "")

    def test_old_version_discarded(self):
        self.file.write_text(json.dumps({
            "v": remote_logo.CACHE_VERSION - 1,
            "map": {"CCTV-1": ["https://x/1.png", time.time()]},
        }), encoding="utf-8")
        self.assertEqual(RemoteLogos(self.file).cached("CCTV-1"), "")

    def test_current_version_loads(self):
        self.file.write_text(json.dumps({
            "v": remote_logo.CACHE_VERSION,
            "map": {"CCTV-1": ["https://x/1.png", time.time()]},
        }), encoding="utf-8")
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


class TestProbe(unittest.TestCase):
    """探测的判定标准：只认「直接给 PNG」的地址，跟着跳转不算数。

    踩过的坑：jsdelivr 的几个国内镜像改成 301 跳到 raw.githubusercontent.com，
    旧代码跟着跳转，于是验证通过、写进 m3u 的却是会跳走的地址，飞牛拿到 301
    就放弃，用户看到的是一片灰块。
    """

    class _Resp:
        def __init__(self, body: bytes, ctype: str):
            self._body = body
            self.headers = {"Content-Type": ctype}

        def read(self, _n: int = -1) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def setUp(self):
        import urllib.error

        self.err = urllib.error
        self.calls: list[str] = []
        self._orig = remote_logo._OPENER

    def tearDown(self):
        remote_logo._OPENER = self._orig

    def _install(self, behave):
        calls = self.calls

        class _Opener:
            def open(self, request, timeout=None):   # noqa: A003, ARG002
                calls.append(request.full_url)
                return behave(request.full_url)

        remote_logo._OPENER = _Opener()

    def test_all_404_stops_after_first_mirror(self):
        """三家镜像同属一个仓库：全 404 就不该再打另外两家。

        不短路的话每个没图的台要打 18 次请求，173 个台预热 170 秒；
        短路后最多 6 次。
        """
        err = self.err

        def behave(url):
            raise err.HTTPError(url, 404, "nf", {}, None)

        self._install(behave)
        self.assertEqual(remote_logo.probe("不存在的台"), "")
        hosts = {u.split("/")[2] for u in self.calls}
        self.assertEqual(len(hosts), 1, f"不该换镜像，实际打了 {hosts}")
        self.assertLessEqual(len(self.calls), 6)

    def test_network_error_does_try_next_mirror(self):
        err = self.err

        def behave(url):
            raise err.URLError("boom")

        self._install(behave)
        self.assertEqual(remote_logo.probe("某台"), "")
        hosts = {u.split("/")[2] for u in self.calls}
        self.assertGreater(len(hosts), 1, "网络级失败应该换下一家镜像")
        self.assertEqual(len(hosts), len({m.split("/")[2] for m in remote_logo.MIRRORS}))

    def test_redirect_is_not_accepted(self):
        """301 不算有图——写进 m3u 的是那条会跳走的地址，客户端大概率跳不过去。"""
        err = self.err

        def behave(url):
            raise err.HTTPError(url, 301, "Moved", {}, None)

        self._install(behave)
        self.assertEqual(remote_logo.probe("CCTV-1"), "")

    def test_falls_back_to_mirror_that_serves_bytes(self):
        err = self.err
        good = remote_logo.MIRRORS[0]

        def behave(url):
            if url == good.format(name="CCTV1"):
                return self._Resp(remote_logo.PNG_MAGIC + b"0" * 40, "image/png")
            raise err.HTTPError(url, 301, "Moved", {}, None)

        self._install(behave)
        self.assertEqual(remote_logo.probe("CCTV-1"), good.format(name="CCTV1"))

    def test_html_page_with_png_magic_rejected(self):
        """有的镜像先回一张「正在跳转」的 html，光看字节前缀会误判。"""

        def behave(url):
            return self._Resp(remote_logo.PNG_MAGIC + b"0" * 40, "text/html; charset=utf-8")

        self._install(behave)
        self.assertEqual(remote_logo.probe("CCTV-1"), "")


class TestSetting(unittest.TestCase):
    def test_coerce_bool(self):
        self.assertIs(settings_mod.coerce_panel({"fly_logo": True})["fly_logo"], True)
        self.assertIs(settings_mod.coerce_panel({"fly_logo": "1"})["fly_logo"], True)
        self.assertIs(settings_mod.coerce_panel({"fly_logo": False})["fly_logo"], False)
        self.assertIs(settings_mod.coerce_panel({"fly_logo": "0"})["fly_logo"], False)


if __name__ == "__main__":
    unittest.main()
