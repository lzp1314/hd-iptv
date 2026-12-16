"""按序号主动追片（B 方案）。

CCTV-6 的短板是「一片 3 秒、清单只列 3 片」——一共 9 秒内容，而同一个清单地址
连取几次就 403。于是老逻辑每 5 秒刷一次清单、每十几秒换一次入口、每分钟换好几
张票，403 计数全是自己刷出来的。

这里锁住新的那条路：窗口里有新片就按序号把下一片追回来接到尾部，清单刷新退化
成「一分钟一次续票」。同时锁住三条自律——追不到要安静停下、连续失手要冷却、
非央视频不追（追回来没人用）。
"""

from __future__ import annotations

import re
import time
import unittest

from iptvhd import relay as relay_mod
from iptvhd.relay import Relay, _Window

TOKEN = "https://hlsliveali-cdn.ysp.cctv.cn/TOKEN"
HEAD = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:3"]


def _segs(start: int, count: int, each: float = 3.0) -> list[tuple[float, str, str, bool]]:
    return [
        (each, f"{TOKEN}/seg-{start + i}.ts?svrtime=1786524272", "", False)
        for i in range(count)
    ]


def _window(start: int = 100, count: int = 3, each: float = 3.0, now: float | None = None) -> _Window:
    w = _Window()
    w.feed(HEAD, start, _segs(start, count, each), now if now is not None else time.time())
    return w


class BridgeTest(unittest.TestCase):
    """短分片台没有 SEGMENT_RANGE 标签时的缺口补齐。

    追片让窗口一直贴着直播走，但每 45 秒仍要刷一次清单续票。那时清单常常比
    窗口快一两片——补不回来就会整窗重建、给播放器一个 DISCONTINUITY。
    """

    def _numbers(self, w: _Window) -> list[int]:
        return [int(re.search(r"-(\d+)\.ts", s[1]).group(1)) for s in w.segs]

    def test_bridges_one_segment_gap(self) -> None:
        w = _window(start=100, count=3)
        w.feed(HEAD, 104, _segs(104, 3), time.time())   # 缺 103
        self.assertEqual(self._numbers(w), list(range(100, 107)))
        self.assertFalse(w.segs[0][3], "补得上就不该有 DISCONTINUITY")

    def test_bridges_three_segment_gap(self) -> None:
        w = _window(start=100, count=3)
        w.feed(HEAD, 106, _segs(106, 3), time.time())   # 缺 103~105
        self.assertEqual(self._numbers(w), list(range(100, 109)))

    def test_refuses_big_gap_without_range_tag(self) -> None:
        """没有留存范围作护栏：缺太多就只能重建，别自己编一堆地址。"""
        w = _window(start=100, count=3)
        w.feed(HEAD, 109, _segs(109, 3), time.time())   # 缺 6 片
        self.assertEqual(self._numbers(w), [109, 110, 111])
        self.assertTrue(w.segs[0][3], "重建后首片要带 DISCONTINUITY")


class ChaseNext(unittest.TestCase):
    def test_points_at_next_sequence(self) -> None:
        w = _window(start=100, count=3)
        plan = w.chase_next()
        self.assertIsNotNone(plan)
        number, proto, each = plan
        self.assertEqual(number, 103)
        self.assertIn("seg-102.ts", proto)
        self.assertAlmostEqual(each, 3.0)

    def test_none_without_numbered_name(self) -> None:
        """序号猜不出来就别追——猜错会让整条时间轴错位。"""
        w = _Window()
        w.feed(HEAD, 0, [(3.0, "https://example.com/a/b.ts", "", False)], time.time())
        self.assertIsNone(w.chase_next())

    def test_none_when_name_number_disagrees_with_window(self) -> None:
        """文件名里的序号和窗口算出来的对不上（换过 CDN 基准），不追。"""
        w = _window(start=100, count=3)
        w.seq0 = 500  # 人为把窗口序号推歪
        self.assertIsNone(w.chase_next())

    def test_none_on_empty_window(self) -> None:
        self.assertIsNone(_Window().chase_next())


class AppendChased(unittest.TestCase):
    def test_appends_and_advances_output(self) -> None:
        w = _window(start=100, count=3)
        before = w.first_out
        nxt = f"{TOKEN}/seg-103.ts?svrtime=1786524272"
        ok = w.append_chased(w.segs[-1][1], nxt, 3.0, time.time())
        self.assertTrue(ok)
        self.assertEqual(len(w.segs), 4)
        self.assertEqual(w.segs[-1][1], nxt)
        # 对外序号只会往前，绝不回退
        self.assertEqual(w.first_out, before)
        self.assertEqual(w.out[-1], before + 3)
        self.assertEqual(w.chased, 1)

    def test_rejects_when_window_moved(self) -> None:
        """追片回来时窗口已经并过新清单：这一片多半重复，丢掉。"""
        w = _window(start=100, count=3)
        stale_proto = w.segs[-1][1]
        w.feed(HEAD, 103, _segs(103, 3), time.time())  # 窗口往前滚了
        ok = w.append_chased(stale_proto, f"{TOKEN}/seg-103.ts?svrtime=1", 3.0, time.time())
        self.assertFalse(ok)
        self.assertEqual(w.chased, 0)

    def test_keeps_window_bounded(self) -> None:
        from iptvhd.relay import _WINDOW_SEGMENTS

        w = _window(start=100, count=_WINDOW_SEGMENTS)
        proto = w.segs[-1][1]
        number = w.seq0 + len(w.segs)
        w.append_chased(proto, f"{TOKEN}/seg-{number}.ts?svrtime=1", 3.0, time.time())
        self.assertEqual(len(w.segs), _WINDOW_SEGMENTS)
        # 裁掉首片之后 seq0 跟着前进，chase_next 才不会一直指向老序号
        self.assertEqual(w.seq0, 101)
        self.assertEqual(w.chase_next()[0], 101 + _WINDOW_SEGMENTS)


class Scripted(Relay):
    """按脚本返回分片响应：``script`` 的 key 是文件名里的序号。"""

    def __init__(self, statuses: dict[int, int] | None = None, **options) -> None:
        super().__init__(lambda slug: (f"{TOKEN}/1.m3u8", "qqlive"), **options)
        self.statuses = statuses or {}
        self.fetched: list[str] = []
        self.chase_requested: list[str] = []

    def _fetch(self, url, ua, *, timeout=None):  # noqa: ANN001 - 测试替身
        self.fetched.append(url)
        name = url.rsplit("/", 1)[-1]
        try:
            number = int(name.split("-")[-1].split(".")[0])
        except (IndexError, ValueError):
            number = -1
        status = self.statuses.get(number, 200)
        body = b"\x47" * 188 if status == 200 else b""
        return status, {"Content-Type": "video/mp2t"}, body, url

    chase_requested: list[str]

    def _ensure_chase_loop(self, slug: str) -> None:
        """测试里不真的起线程：这里只验调度决策，追片本身由 ChaseOne 覆盖。"""
        self.chase_requested.append(slug)


def _relay(statuses: dict[int, int] | None = None, **options) -> Scripted:
    options.setdefault("warm", False)
    return Scripted(statuses, **options)


def _attach(relay: Relay, slug: str = "cctv6", start: int = 100, count: int = 3,
            age: float = 0.0) -> _Window:
    """塞一个已经攒了几片的窗口进去，``age`` 是「最后一片多久之前」。"""
    w = _window(start=start, count=count, now=time.time() - age)
    with relay._lock:
        relay._windows[slug] = w
        relay._active[slug] = time.time()
    return w


def _arm(relay: Relay, slug: str = "cctv6") -> None:
    """把追片时刻表拨到过去，等价于「这个台已经追了一阵、这片该追了」。"""
    relay._chase_due[slug] = time.time() - 0.5


class ChaseOwns(unittest.TestCase):
    def test_owns_channel_when_ready(self) -> None:
        relay = _relay()
        w = _attach(relay, age=3.0)
        self.assertTrue(relay._chase_owns("cctv6", w, time.time()))

    def test_first_sight_arms_the_schedule(self) -> None:
        """第一次看到这个台：最后一片刚拿到，下一片要等一片的时长。"""
        relay = _relay()
        _attach(relay, age=0.2)
        relay._chase_one("cctv6")
        # 这一拍只是把时刻表排上，不该立刻去要一片
        self.assertEqual(relay.fetched, [])
        self.assertGreater(relay._chase_due["cctv6"], time.time() + 2.0)

    def test_schedule_does_not_drift(self) -> None:
        """时间表按「加一片」前进，不按「现在」重置——这是误差不累积的关键。"""
        relay = _relay()
        _attach(relay, age=3.0)
        base = time.time() - 0.5
        relay._chase_due["cctv6"] = base
        relay._chase_one("cctv6")
        # 追完一片，时刻表只往前挪 3 秒（等于一片），不会追到 now 上
        self.assertAlmostEqual(relay._chase_due["cctv6"], base + 3.0, places=1)

    def test_hands_back_after_refresh_window(self) -> None:
        """太久没真正见过上游清单：让路刷一次续票（票约 110 秒过期）。"""
        relay = _relay()
        w = _attach(relay)
        w.fed_at = time.time() - (relay_mod._CHASE_STOP + 5.0)
        self.assertFalse(relay._chase_owns("cctv6", w, time.time()))

    def test_never_chases_non_ysp(self) -> None:
        """direct 模式下别的源由播放器直连，追回来没人用，纯烧出口。"""
        relay = _relay()
        w = _Window()
        w.feed(HEAD, 0, [(3.0, "https://example.com/seg-10.ts", "", False)], time.time() - 5)
        with relay._lock:
            relay._windows["other"] = w
        self.assertFalse(relay._chase_owns("other", w, time.time()))

    def test_respects_cooldown(self) -> None:
        relay = _relay()
        w = _attach(relay, age=5.0)
        relay._chase_cool["cctv6"] = time.time() + 30
        self.assertFalse(relay._chase_owns("cctv6", w, time.time()))


class ChaseOne(unittest.TestCase):
    def test_success_extends_window_and_warms_cache(self) -> None:
        relay = _relay()
        w = _attach(relay, age=3.0)
        _arm(relay)
        proto = w.segs[-1][1]
        relay._chase_one("cctv6")
        self.assertEqual(relay.chased, 1)
        self.assertEqual(len(w.segs), 4)
        self.assertIn("seg-103.ts", w.segs[-1][1])
        self.assertNotEqual(w.segs[-1][1], proto)
        # 追回来的片同时进了分片缓存，播放器要这一片时直接命中
        self.assertTrue(relay._segments.peek(w.segs[-1][1]))

    def test_failure_is_quiet_and_cools_down_after_three(self) -> None:
        """追不到是常态（那片还没生成）：不记失败、不重试，连失三次才停手。"""
        relay = _relay(statuses={103: 404, 104: 404, 105: 404, 106: 404})
        w = _attach(relay, age=3.0)
        _arm(relay)
        for _ in range(3):
            relay._chase_one("cctv6")
        self.assertEqual(relay.chased, 0)
        self.assertEqual(len(w.segs), 3)          # 窗口没被污染
        self.assertEqual(relay.failures, 0)       # 没算进「上游拒绝」
        self.assertGreater(relay._chase_cool.get("cctv6", 0.0), time.time())

    def test_single_shot_no_retry(self) -> None:
        relay = _relay(statuses={103: 403})
        _attach(relay, age=3.0)
        _arm(relay)
        relay._chase_one("cctv6")
        self.assertEqual(len(relay.fetched), 1)


class SweepPrefersChase(unittest.TestCase):
    def test_no_manifest_refresh_while_chasing(self) -> None:
        """只要归追片管，就不排清单刷新——刷清单才是换票和 403 的来源。"""
        relay = _relay()
        _attach(relay, age=6.0)
        _arm(relay)
        relay._sweep()
        lists = [u for u in relay.fetched if u.endswith(".m3u8")]
        self.assertEqual(lists, [])
        self.assertEqual(relay.chase_requested, ["cctv6"])

    def test_falls_back_to_refresh_when_cooled(self) -> None:
        relay = _relay()
        _attach(relay, age=6.0)
        _arm(relay)
        relay._chase_cool["cctv6"] = time.time() + 60
        relay._sweep()
        self.assertTrue(any(u.endswith(".m3u8") for u in relay.fetched))


class RenewWhileChasing(unittest.TestCase):
    """续票和追片并行（2026-12-05 的 36 秒空档）。

    以前 ``_CHASE_REFRESH`` 一个常量同时表示两件事：「该续票了」和「追片让路」。
    于是续票那一枪失败 → ``_next_try`` 退避 → 窗口 ``at`` 不再更新 → 超过
    ``_STALE_MAX`` 判「死透」→ 退避升到 30 秒，而追片因为 ``fed_at`` 没变
    一直不接管。整个台停摆，窗口只有 27 秒内容，播放器就停在最后一帧。

    现在续票点只负责「顺手排一次清单刷新」，追片要等到接近票过期才让路。
    """

    def test_still_owns_past_renew_point(self) -> None:
        """过了 45 秒续票点，追片仍然接管——票还有一半寿命。"""
        relay = _relay()
        w = _attach(relay, age=60.0)
        self.assertTrue(relay._chase_owns("cctv6", w, time.time()))

    def test_hands_back_near_ticket_expiry(self) -> None:
        relay = _relay()
        w = _attach(relay, age=relay_mod._CHASE_STOP + 5.0)
        self.assertFalse(relay._chase_owns("cctv6", w, time.time()))

    def test_sweep_renews_without_stopping_chase(self) -> None:
        relay = _relay()
        _attach(relay, age=relay_mod._CHASE_REFRESH + 5.0)
        _arm(relay)
        relay._sweep()
        self.assertEqual(relay.chase_requested, ["cctv6"], "追片不能停")
        self.assertTrue(any(u.endswith(".m3u8") for u in relay.fetched),
                        "到续票点要顺手排一次清单刷新")

    def test_renew_is_throttled(self) -> None:
        """续票是并行的了，得节流：10 秒内不重复排，不然每秒一枪。"""
        relay = _relay()
        _attach(relay, age=relay_mod._CHASE_REFRESH + 5.0)
        _arm(relay)
        relay._sweep()
        first = len([u for u in relay.fetched if u.endswith(".m3u8")])
        relay._sweep()
        second = len([u for u in relay.fetched if u.endswith(".m3u8")])
        self.assertEqual(first, second)


class RejectedTicket(unittest.TestCase):
    """被上游拒（403/417）和「这一片还没生成」（404）不是一回事。

    2026-12-06 现场：央视频对同一出口短时连拒，追片还在拿同一张死票往前顶，
    连丢三片（约 9 秒）才交还；交还后 ``_sweep`` 拿到的仍是这张票，刷一次拒
    一次，窗口 9 秒被耗干，播放器停在 0:00。所以：被拒连丢两次就交还，并且
    必须把这张票作废（``_cache`` 清空），下一次一定换新的。
    """

    def _seed_ticket(self, relay: Relay, slug: str = "cctv6") -> None:
        relay._cache[slug] = (time.time(), f"{TOKEN}/1.m3u8", "qqlive")

    def test_two_403s_drop_the_ticket(self) -> None:
        relay = _relay(statuses={103: 403, 104: 403})
        _attach(relay, age=3.0)
        self._seed_ticket(relay)

        _arm(relay)
        relay._chase_one("cctv6")            # 第一发被拒：还允许再试一次
        self.assertLess(relay._chase_cool.get("cctv6", 0.0), time.time())
        self.assertIn("cctv6", relay._cache)

        _arm(relay)
        relay._chase_one("cctv6")            # 第二发被拒：交还 + 作废票据
        self.assertGreater(relay._chase_cool.get("cctv6", 0.0), time.time())
        self.assertNotIn("cctv6", relay._cache, "死票必须丢掉，否则 _sweep 拿它继续刷")
        self.assertIn("cctv6", relay._resume_chase)

    def test_404_still_waits_for_three(self) -> None:
        """404 是「这片还没生成」，属于正常边界，不该两发就换票。"""
        relay = _relay(statuses={103: 404, 104: 404, 105: 404, 106: 404})
        _attach(relay, age=3.0)
        self._seed_ticket(relay)
        _arm(relay)
        relay._chase_one("cctv6")
        _arm(relay)
        relay._chase_one("cctv6")
        self.assertIn("cctv6", relay._cache)
        _arm(relay)
        relay._chase_one("cctv6")
        # 三次才停手，而且票**不丢**：404 说明序号不再 +1，换张清单重新对齐
        # 就行，没必要作废一张还能用的票。
        self.assertGreater(relay._chase_cool.get("cctv6", 0.0), time.time())
        self.assertIn("cctv6", relay._cache)

    def test_segment_rejects_drop_the_ticket(self) -> None:
        """播放器侧连拒两次同样要作废票据——追片停下时这条链没人看着。"""
        relay = _relay()
        self._seed_ticket(relay)
        relay._note_seg_reject("cctv6")
        self.assertIn("cctv6", relay._cache)
        relay._note_seg_reject("cctv6")
        self.assertNotIn("cctv6", relay._cache)
        self.assertGreater(relay._chase_cool.get("cctv6", 0.0), time.time())

    def test_new_ticket_resumes_chase_immediately(self) -> None:
        """新票一并进来就解除追片冷却，不白等十几秒（窗口只有 9 秒）。"""
        relay = _relay()
        _attach(relay, age=3.0)
        relay._resume_chase.add("cctv6")
        relay._chase_cool["cctv6"] = time.time() + 12
        media = (
            "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:3\n"
            "#EXT-X-MEDIA-SEQUENCE:103\n"
            f"#EXTINF:3.0,\n{TOKEN}/seg-103.ts\n"
        )
        relay._absorb("cctv6", media, f"{TOKEN}/1.m3u8")
        self.assertNotIn("cctv6", relay._chase_cool)
        self.assertNotIn("cctv6", relay._resume_chase)


if __name__ == "__main__":
    unittest.main()
