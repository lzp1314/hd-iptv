"""iretcode=8（频道此刻没信号）要「原地立刻再问一次」（C 方案）。

用户现场：点开 CCTV-6 报一句 ``iretcode=8``，退出来重进又好了——说明这不是
「台坏了」，是节目切换的一两秒空档。老实现把它丢进 ``except YspError`` 分支：
先睡 1.2 秒、再换地址族重取一张票。空档期间换族换票毫无意义，等完反而错过。

这里锁住三点：
* iretcode=8 走单独的异常类型，不和「授权没了」「参数错了」混在一起；
* resolve 逮到它就**同族、同客户端、零等待**再问一次；
* relay 那边给的间歇是几秒级（3 秒起、15 秒封顶），不是 403 的分钟级退避——
  否则一两秒的空档会变成十几秒黑屏。
"""

from __future__ import annotations

import json
import time
import unittest
from unittest import mock

from iptvhd import ysp
from iptvhd.net import Response
from iptvhd.relay import Relay


def _manifest() -> bytes:
    return b"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4.000,\nseg1.ts\n"


def _info(**extra) -> bytes:
    return json.dumps({"iretcode": 0, "playurl": "https://good-node.example/tok/cctv6.m3u8",
                       **extra}).encode()


class FakeClient:
    """记下每次用的是哪条地址族，方便断言「没换族」。"""

    seen: list[str] = []

    def __init__(self, **kw):
        self.ip_mode = kw.get("ip_mode", "auto")

    def with_mode(self, mode):
        return FakeClient(ip_mode=mode)

    def get(self, url, **kw):
        if url.startswith(ysp._INFO_URL):
            FakeClient.seen.append(self.ip_mode)
            payload = FakeClient.script.pop(0) if FakeClient.script else _info()
            return Response(url=url, status=200,
                            headers={"content-type": "application/json"}, body=payload)
        return Response(url=url, status=200,
                        headers={"content-type": "application/vnd.apple.mpegurl"},
                        body=_manifest())


class PlayInfoCodeTest(unittest.TestCase):
    def _call(self, payload: bytes):
        class One:
            def __init__(self, **kw):
                pass

            def get(self, url, **kw):
                return Response(url=url, status=200,
                                headers={"content-type": "application/json"}, body=payload)

        with mock.patch.object(ysp, "HttpClient", One), \
             mock.patch.object(ysp, "pace", lambda *a, **k: None):
            return ysp.play_info("2024078601", "600004078")

    def test_code_8_is_transient(self):
        with self.assertRaises(ysp.YspTransient) as ctx:
            self._call(b'{"iretcode":8,"errinfo":"no signal"}')
        self.assertIn("iretcode=8", str(ctx.exception))
        # 文案要能让人判断「等等就好」，不是「这台的授权没了」
        self.assertIn("重试", str(ctx.exception))

    def test_code_12_still_unavailable(self):
        with self.assertRaises(ysp.YspUnavailable):
            self._call(b'{"iretcode":12,"errinfo":"copyright"}')

    def test_other_code_is_plain_error(self):
        with self.assertRaises(ysp.YspError) as ctx:
            self._call(b'{"iretcode":25,"errinfo":"need login"}')
        self.assertNotIsInstance(ctx.exception, ysp.YspTransient)


class ResolveTransientTest(unittest.TestCase):
    def setUp(self) -> None:
        FakeClient.seen = []

    def _run(self, script: list[bytes], attempts: int = 3):
        FakeClient.script = list(script)
        with mock.patch.object(ysp, "HttpClient", FakeClient), \
             mock.patch.object(ysp, "pace", lambda *a, **k: None), \
             mock.patch.object(ysp.time, "sleep", lambda *a, **k: None):
            return ysp.resolve("2024078601", "600004078", ip_mode="ipv4", attempts=attempts)

    def test_retries_in_place_without_switching_family(self) -> None:
        url, _play, _first = self._run([b'{"iretcode":8}', _info()])
        self.assertIn("good-node", url)
        self.assertEqual(FakeClient.seen, ["ipv4", "ipv4"], "空档要同族原地重试，不该换族")

    def test_gives_up_after_one_in_place_retry(self) -> None:
        """同一轮里最多问两次——原地死磕会把一两秒的空档变成无限循环。"""
        FakeClient.script = [b'{"iretcode":8}', b'{"iretcode":8}', _info()]
        url, _play, _first = self._run_no_script_reset()
        self.assertIn("good-node", url)
        # 第一轮：原地重试一次（还是 ipv4）就交回外层；第二轮第一次就拿到清单
        self.assertEqual(FakeClient.seen, ["ipv4", "ipv4", "ipv4"])
        self.assertEqual(len(FakeClient.seen), 3)

    def _run_no_script_reset(self):
        with mock.patch.object(ysp, "HttpClient", FakeClient), \
             mock.patch.object(ysp, "pace", lambda *a, **k: None), \
             mock.patch.object(ysp.time, "sleep", lambda *a, **k: None):
            return ysp.resolve("2024078601", "600004078", ip_mode="ipv4", attempts=3)


class RelayBackoffTest(unittest.TestCase):
    def test_code_8_backs_off_seconds_not_minutes(self) -> None:
        relay = Relay(lambda slug: ("https://x.example/1.m3u8", "qqlive"), warm=False)
        relay._mark_failed("cctv6", "iretcode=8 频道瞬时无信号（节目切换空档），会立刻重试")
        delay = relay._next_try["cctv6"] - time.time()
        self.assertGreater(delay, 1.0)
        self.assertLess(delay, 5.0, "空档不能按 403 那条分钟级退避")
        # 也不该被记成「一次 403」
        self.assertEqual(relay._retry_hits.get("cctv6"), None)

    def test_code_8_stretches_but_caps(self) -> None:
        relay = Relay(lambda slug: ("https://x.example/1.m3u8", "qqlive"), warm=False)
        for _ in range(9):
            relay._mark_failed("cctv6", "iretcode=8 频道瞬时无信号")
        delay = relay._next_try["cctv6"] - time.time()
        self.assertLessEqual(delay, 15.5, "真停播了也不能无限拉长")

    def test_success_clears_transient_counter(self) -> None:
        relay = Relay(lambda slug: ("https://x.example/1.m3u8", "qqlive"), warm=False)
        relay._mark_failed("cctv6", "iretcode=8 频道瞬时无信号")
        self.assertEqual(relay._transient_hits.get("cctv6"), 1)
        text = "#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4.000,\nseg1.ts\n"
        relay._absorb("cctv6", text, "https://x.example/1.m3u8")
        self.assertIsNone(relay._transient_hits.get("cctv6"))


if __name__ == "__main__":
    unittest.main()
