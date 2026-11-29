"""连接层失败（状态码 0）的即时重试。

``status 0`` 不是「上游拒绝」，是根本没连上（DNS / TLS / 建连失败）。这种失败
以前只记一笔就交给播放器等下一轮，一轮就是两秒的画面断粮。这里锁住三条边界：

* 只重试一次——两次都 0 就是路真的不通，再试只是白烧请求；
* 清单重试用短超时，别让播放器陪着等满 8 秒；
* 预热（soft）不重试，它本来只是提前试试。
"""

from __future__ import annotations

import unittest

from iptvhd.relay import Relay, RelayError, encode

BASE = "https://hlsliveali-cdn.ysp.cctv.cn/TOKEN/1.m3u8"

MASTER = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:3
#EXTINF:3.000,
seg-1.ts
#EXTINF:3.000,
seg-2.ts
"""


class Scripted(Relay):
    """按脚本返回响应的 Relay：每个地址配一串 ``(状态码, 正文)``，用完停在最后一项。"""

    def __init__(self, script: dict[str, list[tuple[int, str]]], **options) -> None:
        super().__init__(lambda slug: (BASE, "qqlive"), **options)
        self.script = {k: list(v) for k, v in script.items()}
        self.calls: list[tuple[str, float | None]] = []

    def _fetch(self, url, ua, *, timeout=None):  # noqa: ANN001 - 测试替身
        name = url.rsplit("/", 1)[-1]
        self.calls.append((name, timeout))
        seq = self.script.get(name)
        if not seq:
            return 404, {}, b"", url
        status, body = seq.pop(0) if len(seq) > 1 else seq[0]
        ctype = "video/mp2t" if name.endswith(".ts") else "application/vnd.apple.mpegurl"
        return status, {"Content-Type": ctype}, body.encode(), url


def _relay(script: dict[str, list[tuple[int, str]]], **options) -> Scripted:
    options.setdefault("warm", False)
    return Scripted(script, **options)


class ManifestRetryTest(unittest.TestCase):
    def test_one_blip_is_retried_immediately(self) -> None:
        r = _relay({"1.m3u8": [(0, ""), (200, MASTER)]})
        text = r.playlist("cctv6")
        self.assertEqual(text.count("#EXTINF"), 2, "应该拿到完整的两片清单")
        self.assertEqual(len(r.calls), 2, "首次 0 之后应该立刻再试一次")
        self.assertEqual(r.failures, 0, "重试成功不该记成一次失败")

    def test_retry_uses_short_timeout(self) -> None:
        r = _relay({"1.m3u8": [(0, ""), (200, MASTER)]}, timeout=8.0)
        r.playlist("cctv6")
        first, second = r.calls
        self.assertIsNone(first[1], "首次走默认超时")
        self.assertIsNotNone(second[1], "重试必须带短超时")
        self.assertLessEqual(second[1], 3.0, "重试不该陪着等满 8 秒")

    def test_two_blips_fail_without_a_third_try(self) -> None:
        r = _relay({"1.m3u8": [(0, ""), (0, ""), (200, MASTER)]})
        with self.assertRaises(RelayError):
            r.playlist("cctv6")
        self.assertEqual(len(r.calls), 2, "只允许重试一次")
        self.assertEqual(r.failures, 1)

    def test_warm_up_does_not_retry(self) -> None:
        r = _relay({"1.m3u8": [(0, ""), (200, MASTER)]})
        with self.assertRaises(RelayError):
            r._fetch_raw("cctv6", soft=True)
        self.assertEqual(len(r.calls), 1, "预热只是提前试试，不该重试")

    def test_http_403_is_not_treated_as_connection_failure(self) -> None:
        """403 走换入口 / 换票那条链，不该被这里的「短超时重试」再打一次。"""
        r = _relay({"1.m3u8": [(403, "")]})
        with self.assertRaises(RelayError):
            r.playlist("cctv6")
        timeouts = [c[1] for c in r.calls]
        self.assertTrue(all(t is None for t in timeouts), "403 的重试不该带短超时")


class SegmentRetryTest(unittest.TestCase):
    SEG = "https://hlsliveali-cdn.ysp.cctv.cn/TOKEN/seg-1.ts"

    def test_segment_blip_is_retried(self) -> None:
        r = _relay({"seg-1.ts": [(0, ""), (200, "TS")]})
        status, _ctype, body, _extra = r.resource("cctv6", encode(self.SEG))
        self.assertEqual(status, 200)
        self.assertEqual(body, b"TS")
        self.assertEqual(len(r.calls), 2)
        self.assertEqual(r.failures, 0, "救回来的分片不该记成失败")

    def test_segment_two_blips_raise_without_a_third_try(self) -> None:
        r = _relay({"seg-1.ts": [(0, ""), (0, ""), (200, "TS")]})
        with self.assertRaises(RelayError):
            r.resource("cctv6", encode(self.SEG))
        self.assertEqual(len(r.calls), 2, "只允许重试一次")


if __name__ == "__main__":
    unittest.main()
