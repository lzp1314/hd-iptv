"""连接层失败（状态码 0）的三层救法。

``status 0`` 不是「上游拒绝」，是根本没连上（DNS / TLS / 建连超时）。它对用户
的表现最狠：要么断一下又好了，要么——如果那张票抽到的节点对本机是死的——
**一直取不到清单、始终播不出来**。这里锁住四件事：

* 原址立刻重试一次（短超时），吃掉一秒级抖动；
* 还是不行就换同一张票的**备用入口**（连不上不等于被拒，备用入口可能是通的）；
* 备用入口也不行才换新票，而且换票要节流；
* 失败时把**真实原因**（DNS / 超时 / TLS）写进日志，别只剩一句「上游返回 0」。
"""

from __future__ import annotations

import unittest

from iptvhd.relay import Relay, RelayError, encode

BASE = "https://hlsliveali-cdn.ysp.cctv.cn/TOKEN/1.m3u8"
MIRROR_HOST = "bkhlsliveali-cdn.ysp.cctv.cn"

MASTER = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:3
#EXTINF:3.000,
seg-1.ts
#EXTINF:3.000,
seg-2.ts
"""


class Scripted(Relay):
    """按脚本返回响应的 Relay：每个地址配一串 ``(状态码, 正文)``，用完停在最后一项。

    ``note`` 模拟 ``_fetch`` 里记下的真实原因（0 的时候才有）。
    """

    def __init__(self, script: dict[str, list[tuple[int, str]]], note: str = "", **options) -> None:
        super().__init__(lambda slug: (BASE, "qqlive"), **options)
        self.script = {k: list(v) for k, v in script.items()}
        self.note = note
        self.calls: list[tuple[str, float | None]] = []

    def _fetch(self, url, ua, *, timeout=None):  # noqa: ANN001 - 测试替身
        name = url.rsplit("/", 1)[-1]
        self.calls.append((url, timeout))
        seq = self.script.get(name)
        if not seq:
            return 404, {}, b"", url
        status, body = seq.pop(0) if len(seq) > 1 else seq[0]
        if status == 0 and self.note:
            self._note_fetch_error(url, self.note)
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

    def test_dead_entry_falls_back_to_backup_entry(self) -> None:
        """原址两次都连不上 → 换备用入口。这是「票抽到死节点」的唯一出口。"""
        r = _relay({"1.m3u8": [(0, ""), (0, ""), (200, MASTER)]})
        text = r.playlist("cctv6")
        self.assertEqual(text.count("#EXTINF"), 2)
        hosts = [c[0].split("/")[2] for c in r.calls]
        self.assertEqual(hosts[2], MIRROR_HOST, "第三次必须是备用入口，不是原址")
        self.assertEqual(r.entry_switches, 1)
        self.assertEqual(r.failures, 0, "救回来了就不算失败")

    def test_blips_escalate_entry_then_ticket_then_give_up(self) -> None:
        r = _relay({"1.m3u8": [(0, "")]})
        with self.assertRaises(RelayError):
            r.playlist("cctv6")
        self.assertEqual(len(r.calls), 4, "原址重试 → 备用入口 → 换票，各一次")
        self.assertEqual(r.entry_switches, 1)
        self.assertEqual(r.failures, 1, "一轮下来只记一次失败")

    def test_cold_failure_sets_a_short_backoff(self) -> None:
        """连不上不能按 1 秒的节拍反复撞同一个死节点。"""
        r = _relay({"1.m3u8": [(0, "")]})
        with self.assertRaises(RelayError):
            r.playlist("cctv6")
        self.assertGreater(r._next_try.get("cctv6", 0.0), 0.0, "必须留下一段退避")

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

    def test_empty_200_is_retried_and_recovers(self) -> None:
        """200 空正文是「这一枪空手而归」，原址再要一次往往就有。"""
        r = _relay({"1.m3u8": [(200, ""), (200, MASTER)]})
        text = r.playlist("cctv6")
        self.assertEqual(text.count("#EXTINF"), 2)
        self.assertEqual(len(r.calls), 2)
        self.assertEqual(r.failures, 0, "救回来了不该记失败")

    def test_empty_200_falls_back_to_backup_entry(self) -> None:
        """两次空正文 → 换备用入口，和「连不上」走同一条链。"""
        r = _relay({"1.m3u8": [(200, ""), (200, ""), (200, MASTER)]})
        text = r.playlist("cctv6")
        self.assertEqual(text.count("#EXTINF"), 2)
        hosts = [c[0].split("/")[2] for c in r.calls]
        self.assertEqual(hosts[2], MIRROR_HOST)
        self.assertEqual(r.entry_switches, 1)


class FailureReasonTest(unittest.TestCase):
    """状态码 0 必须带上「为什么」，并且分类记到不同的计数器上。"""

    def test_dns_failure_is_recorded_separately(self) -> None:
        r = _relay({"1.m3u8": [(0, "")]}, note="域名解析失败")
        with self.assertRaises(RelayError) as ctx:
            r.playlist("cctv6")
        self.assertIn("域名解析失败", str(ctx.exception), "错误文案里要有真实原因")
        self.assertEqual(r.dns_failures, 1, "DNS 失败单独记")
        self.assertEqual(r.failures, 0, "不能混进「上游拒绝」")
        stats = r.stats()
        self.assertIsNotNone(stats["last_dns_failure_ago"], "DNS 失败要记最近发生时间")
        self.assertLess(stats["last_dns_failure_ago"], 5, "刚发生的失败距今应接近 0")
        self.assertIn("域名解析失败", stats["last_dns_failure"])
        self.assertIsNone(stats["last_failure_ago"], "没发生上游失败时不能编一个时间")
        self.assertEqual(stats["last_failure"], "")

    def test_dns_failure_backs_off_longer(self) -> None:
        r = _relay({"1.m3u8": [(0, "")]}, note="DNS 解析超时")
        with self.assertRaises(RelayError):
            r.playlist("cctv6")
        dns_gap = r._next_try["cctv6"]
        r2 = _relay({"1.m3u8": [(0, "")]}, note="TimeoutError: timed out")
        with self.assertRaises(RelayError):
            r2.playlist("cctv6")
        self.assertGreater(dns_gap, r2._next_try["cctv6"], "DNS 的负缓存是 15 秒，退避要更长")

    def test_timeout_message_keeps_plain_failure_counter(self) -> None:
        r = _relay({"1.m3u8": [(0, "")]}, note="TimeoutError: timed out")
        with self.assertRaises(RelayError) as ctx:
            r.playlist("cctv6")
        self.assertIn("TimeoutError", str(ctx.exception))
        self.assertEqual(r.failures, 1)
        self.assertEqual(r.dns_failures, 0)
        stats = r.stats()
        self.assertIsNotNone(stats["last_failure_ago"])
        self.assertIn("TimeoutError", stats["last_failure"])
        self.assertIsNone(stats["last_dns_failure_ago"], "上游失败不能写到 DNS 那一格")

    def test_recovery_keeps_last_failure_for_history(self) -> None:
        """恢复后累计失败不清零，但保留最近失败时间/原因供面板区分「已恢复」。"""
        r = _relay({"1.m3u8": [(0, "")]}, note="TimeoutError: timed out")
        with self.assertRaises(RelayError):
            r.playlist("cctv6")
        first = r.stats()
        self.assertIsNotNone(first["last_failure_ago"])

        r.script["1.m3u8"] = [(200, MASTER)]
        r._next_try.clear()
        text = r.playlist("cctv6")
        self.assertEqual(text.count("#EXTINF"), 2, "恢复后应能正常取到清单")
        after = r.stats()
        self.assertEqual(after["failures"], 1, "累计计数不清零")
        self.assertIsNotNone(after["last_failure_ago"], "最近失败时间要保留，面板据此显示「已恢复」")
        self.assertGreaterEqual(after["last_failure_ago"], first["last_failure_ago"])
        self.assertIn("TimeoutError", after["last_failure"])

    def test_empty_200_is_not_reported_as_200(self) -> None:
        """200 但正文是空的：既不是成功也不是「拒绝」，文案必须说清楚。

        以前这里写「上游返回 200」，面板就变成「拒绝过 17 次（上游返回 200）」
        ——自相矛盾，看的人只会以为程序坏了。
        """
        r = _relay({"1.m3u8": [(200, "")]})
        with self.assertRaises(RelayError) as ctx:
            r.playlist("cctv6")
        self.assertIn("空内容", str(ctx.exception))
        self.assertNotIn("返回 200", str(ctx.exception))
        self.assertEqual(r.failures, 1)

    def test_connection_failure_without_note_says_so(self) -> None:
        """没有原因备注时也不能只留一个 0，那看起来像程序 bug。"""
        r = _relay({"1.m3u8": [(0, "")]})
        with self.assertRaises(RelayError) as ctx:
            r.playlist("cctv6")
        self.assertIn("连不上", str(ctx.exception))


class SegmentRetryTest(unittest.TestCase):
    SEG = "https://hlsliveali-cdn.ysp.cctv.cn/TOKEN/seg-1.ts"

    def test_segment_blip_is_retried(self) -> None:
        r = _relay({"seg-1.ts": [(0, ""), (200, "TS")]})
        status, _ctype, body, _extra = r.resource("cctv6", encode(self.SEG))
        self.assertEqual(status, 200)
        self.assertEqual(body, b"TS")
        self.assertEqual(len(r.calls), 2)
        self.assertEqual(r.failures, 0, "救回来的分片不该记成失败")

    def test_segment_dead_entry_uses_mirror(self) -> None:
        """分片连不上也换镜像入口：节点死掉时，另一个入口常常是通的。"""
        r = _relay({"seg-1.ts": [(0, ""), (0, ""), (200, "TS")]})
        status, _ctype, body, _extra = r.resource("cctv6", encode(self.SEG))
        self.assertEqual(status, 200)
        self.assertEqual(body, b"TS")
        hosts = [c[0].split("/")[2] for c in r.calls]
        self.assertEqual(hosts[2], MIRROR_HOST)
        self.assertEqual(r.segment_entry_switches, 1)

    def test_segment_gives_up_after_mirror(self) -> None:
        r = _relay({"seg-1.ts": [(0, "")]})
        with self.assertRaises(RelayError):
            r.resource("cctv6", encode(self.SEG))
        self.assertEqual(len(r.calls), 4, "原址 → 原址 → 镜像 → 原址，然后放弃")


if __name__ == "__main__":
    unittest.main()
