"""央视频地址族策略与按族冷却（2026-12-16 实测重写）。

现场实测（E1 探测：
* 输出按单个地址记账：IPv4 与 IPv6 各算各的，一条被限另一条可能完全正常；
* 清单 URL 与取票时的地址族绑定——拿 v6 的票去 v4 取清单仍然 403，
  所以换族必须重换票（重新 play_info + 重新取清单），不能只换连接；
* 惩罚期实测 20~40 分钟（E4，每 10 分钟单探不续期；首个重罚样本约 60 分钟）。

所以这里锁住：
1. auto 默认先走 v4，被 403 就冷却这一族、换另一族用新票整轮重来；
2. 两条族都在冷却 → 直接报冷却，不再发请求；
3. 手动固定 ipv4 / ipv6 严格只走这一族，不偷偷换族；
4. 冷却按 10→15→20 分钟升档，成功一次清零并记成 auto 首选族。

不联网，全部 mock。
"""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from iptvhd import ysp
from iptvhd.net import Response
from iptvhd.service import State, make_handler
from iptvhd.settings import load_settings


def _manifest() -> bytes:
    return b"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4.000,\nseg1.ts\n"


class _Fake:
    """假客户端：按 ip_mode 决定走哪族；blocked 里的族一律 403。"""

    blocked: set[str] = set()       # 清单接口 403 的族
    api_blocked: set[str] = set()   # 取票接口 403 的族
    seen: list[str] = []

    def __init__(self, **kw):
        self.ip_mode = kw.get("ip_mode", "auto")

    def with_mode(self, mode: str) -> "_Fake":
        return _Fake(ip_mode=mode)

    def _fam(self) -> str:
        return "ipv6" if self.ip_mode == "ipv6" else "ipv4"

    def get(self, url: str, **kw) -> Response:
        fam = self._fam()
        code = socket.AF_INET6 if fam == "ipv6" else socket.AF_INET
        if url.startswith(ysp._INFO_URL):
            _Fake.seen.append(f"info:{fam}")
            if fam in _Fake.api_blocked:
                return Response(url=url, status=403, body=b"", headers={}, family=code)
            body = json.dumps({
                "iretcode": 0,
                "playurl": f"https://cdn.example/tok/cctv9.m3u8?fam={fam}",
            }).encode()
            return Response(url=url, status=200,
                            headers={"content-type": "application/json"},
                            body=body, family=code)
        _Fake.seen.append(f"manifest:{fam}")
        if fam in _Fake.blocked:
            return Response(url=url, status=403, body=b"denied", headers={}, family=code)
        return Response(url=url, status=200,
                        headers={"content-type": "application/vnd.apple.mpegurl"},
                        body=_manifest(), family=code)


class FamilyCooldownTest(unittest.TestCase):
    def setUp(self):
        ysp.reset_deny()

    def tearDown(self):
        ysp.reset_deny()

    def test_block_escalates_schedule_minutes(self):
        for want in (600.0, 900.0, 1200.0, 1200.0):
            before = time.time()
            ysp.note_family_blocked("ipv4")
            remain = ysp._family_until["ipv4"] - before
            self.assertGreaterEqual(remain, want - 2.0)
            self.assertLessEqual(remain, want + 2.0)
            self.assertTrue(ysp.family_blocked("ipv4"))

    def test_success_clears_block_and_remembers_pref(self):
        ysp.note_family_blocked("ipv4")
        self.assertTrue(ysp.family_blocked("ipv4"))
        ysp.note_family_ok("ipv4")
        self.assertFalse(ysp.family_blocked("ipv4"))
        self.assertNotIn("ipv4", ysp._family_trips)
        self.assertEqual(ysp._pref_family, "ipv4")

    def test_expired_cooldown_is_released(self):
        ysp.note_family_blocked("ipv4")
        ysp._family_until["ipv4"] = time.time() - 1.0
        self.assertFalse(ysp.family_blocked("ipv4"))

    def test_families_exhausted_only_when_both_blocked(self):
        ysp.note_family_blocked("ipv4")
        self.assertFalse(ysp.families_exhausted())
        ysp.note_family_blocked("ipv6")
        self.assertTrue(ysp.families_exhausted())
        self.assertTrue(ysp.denied())


class ResolveFamilyTest(unittest.TestCase):
    def setUp(self):
        ysp.reset_deny()
        _Fake.blocked = set()
        _Fake.api_blocked = set()
        _Fake.seen = []
        self._patches = [
            mock.patch.object(ysp, "HttpClient", _Fake),
            mock.patch.object(ysp, "pace", lambda *a, **k: None),
            mock.patch.object(ysp.time, "sleep", lambda *a, **k: None),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        ysp.reset_deny()

    def _resolve(self, **kw):
        return ysp.resolve("2024078601", "600004078", "fhd", **kw)

    def test_auto_defaults_to_ipv4(self):
        url, _info, first = self._resolve(ip_mode="auto", attempts=2)
        self.assertIn("fam=ipv4", url)
        self.assertTrue(first.startswith("https://cdn.example/tok/"))
        self.assertEqual(_Fake.seen, ["info:ipv4", "manifest:ipv4"])
        self.assertEqual(ysp._pref_family, "ipv4")

    def test_auto_switches_family_with_fresh_ticket_when_v4_blocked(self):
        _Fake.blocked = {"ipv4"}
        url, _info, _first = self._resolve(ip_mode="auto", attempts=2)
        self.assertIn("fam=ipv6", url)
        self.assertEqual(
            _Fake.seen,
            ["info:ipv4", "manifest:ipv4", "info:ipv6", "manifest:ipv6"],
            "换族必须重新取票：不能拿 v4 的票去 v6 取清单",
        )
        self.assertTrue(ysp.family_blocked("ipv4"))
        self.assertEqual(ysp._pref_family, "ipv6")

    def test_auto_switches_when_ticket_api_blocked(self):
        """取票接口 403 也说明这一族被限：换另一族重取新票。"""
        _Fake.api_blocked = {"ipv4"}
        url, _info, _first = self._resolve(ip_mode="auto", attempts=2)
        self.assertIn("fam=ipv6", url)
        self.assertTrue(ysp.family_blocked("ipv4"))
        self.assertEqual(_Fake.seen, ["info:ipv4", "info:ipv6", "manifest:ipv6"])

    def test_auto_stops_when_both_families_blocked(self):
        _Fake.blocked = {"ipv4", "ipv6"}
        with self.assertRaises(ysp.YspError) as cm:
            self._resolve(ip_mode="auto", attempts=3)
        self.assertEqual(len(_Fake.seen), 4, "每条族只打一次取票 + 一次清单")
        self.assertTrue(ysp.family_blocked("ipv4"))
        self.assertTrue(ysp.family_blocked("ipv6"))
        # 第二次解析：两条族都在冷却，一个请求都不该发
        _Fake.seen = []
        with self.assertRaises(ysp.YspError) as cm2:
            self._resolve(ip_mode="auto", attempts=3)
        self.assertEqual(_Fake.seen, [], "冷却期内不能再敲门，否则把惩罚期续长")
        self.assertIn("冷却", str(cm2.exception))

    def test_strict_ipv6_never_falls_back_to_ipv4(self):
        _Fake.blocked = {"ipv6"}
        with self.assertRaises(ysp.YspError):
            self._resolve(ip_mode="ipv6", attempts=3)
        self.assertEqual(_Fake.seen, ["info:ipv6", "manifest:ipv6"],
                         "手动固定单族就该严格单族，不偷偷换族")
        self.assertTrue(ysp.family_blocked("ipv6"))
        self.assertNotIn("ipv4", _Fake.seen)

    def test_strict_ipv4_ok_and_clears_old_cooldown(self):
        ysp.note_family_blocked("ipv4")
        # 模拟冷却到期
        ysp._family_until["ipv4"] = time.time() - 1.0
        url, _info, _first = self._resolve(ip_mode="ipv4", attempts=2)
        self.assertIn("fam=ipv4", url)
        self.assertFalse(ysp.family_blocked("ipv4"))
        self.assertEqual(ysp._family_trips.get("ipv4"), None)

    def test_preferred_family_first_after_switch(self):
        """上次在 v6 上成功：下一次 auto 先走 v6，不再先撞被封的 v4。"""
        ysp.note_family_blocked("ipv4")
        ysp.note_family_ok("ipv6")
        _Fake.blocked = set()
        url, _info, _first = self._resolve(ip_mode="auto", attempts=2)
        self.assertIn("fam=ipv6", url)
        self.assertEqual(_Fake.seen, ["info:ipv6", "manifest:ipv6"])


class CoolingMessageTest(unittest.TestCase):
    """限流提示要说清是哪一族：IPv4 / IPv6 / 双出口。"""

    def setUp(self):
        ysp.reset_deny()

    def tearDown(self):
        ysp.reset_deny()

    def test_family_waits_reports_both_families(self):
        waits = ysp.family_waits()
        self.assertEqual(set(waits), {"ipv4", "ipv6"})
        self.assertEqual(waits, {"ipv4": 0, "ipv6": 0})
        ysp.note_family_blocked("ipv4")
        waits = ysp.family_waits()
        self.assertGreater(waits["ipv4"], 0)
        self.assertEqual(waits["ipv6"], 0)

    def test_auto_cooling_message_names_double_family(self):
        ysp.note_family_blocked("ipv4")
        ysp.note_family_blocked("ipv6")
        msg = ysp._cooling_message("auto")
        self.assertIn("IPv4", msg)
        self.assertIn("IPv6", msg)
        self.assertIn("双出口", msg)
        self.assertIn("分钟", msg)

    def test_strict_cooling_message_names_family(self):
        ysp.note_family_blocked("ipv6")
        msg = ysp._cooling_message("ipv6")
        self.assertIn("IPv6", msg)
        self.assertIn("限流", msg)


class StatusFamilyWaitsTest(unittest.TestCase):
    """/api/status 的 relay.family_waits：面板黄条据此区分单族与双限流。"""

    def setUp(self):
        ysp.reset_deny()
        self.addCleanup(ysp.reset_deny)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        (self.root / "output").mkdir()
        os.environ.pop("HDIPTV_SECRET", None)
        self.addCleanup(os.environ.pop, "HDIPTV_SECRET", None)
        settings = load_settings(self.root)
        self.state = State(settings)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.state))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def _waits(self) -> dict:
        with urllib.request.urlopen(self.base + "/api/status", timeout=5) as r:
            return json.loads(r.read().decode("utf-8"))["relay"]["family_waits"]

    def test_status_reports_family_waits(self):
        self.assertEqual(self._waits(), {"ipv4": 0, "ipv6": 0})
        ysp.note_family_blocked("ipv4")
        waits = self._waits()
        self.assertGreater(waits["ipv4"], 0)
        self.assertEqual(waits["ipv6"], 0)
        ysp.note_family_blocked("ipv6")
        waits = self._waits()
        self.assertGreater(waits["ipv4"], 0)
        self.assertGreater(waits["ipv6"], 0)

    def test_frontend_banner_uses_family_waits(self):
        js = (Path(__file__).resolve().parent.parent / "web" / "app.js").read_text(
            encoding="utf-8"
        )
        self.assertIn("relay.family_waits", js)
        self.assertIn("双出口限流中", js)
        self.assertIn("IPv4 出口限流中", js)
        self.assertIn("IPv6 出口限流中", js)


class RelayYspClientFamilyTest(unittest.TestCase):
    """relay 取央视频清单用的族必须跟取票时那条一致（清单 URL 与取票族绑定）。"""

    def setUp(self):
        ysp.reset_deny()

    def tearDown(self):
        ysp.reset_deny()

    def _relay(self, **kw):
        from iptvhd.relay import Relay

        return Relay(
            lambda slug: ("https://live-dtocnc-cdn.ysp.cctv.cn/x.m3u8", "qqlive"),
            warm=False,
            **kw,
        )

    def test_strict_mode_is_used(self):
        relay = self._relay(ysp_ip_mode="ipv4")
        self.assertEqual(relay._ysp_client().ip_mode, "ipv4")

    def test_auto_follows_resolve_preferred_family(self):
        relay = self._relay(ysp_ip_mode="auto")
        self.assertEqual(relay._ysp_client().ip_mode, "ipv4", "默认先 v4，与 resolve 一致")
        ysp.note_family_blocked("ipv4")
        ysp.note_family_ok("ipv6")
        self.assertEqual(relay._ysp_client().ip_mode, "ipv6", "取票换到 v6 后取清单也要 v6")
        self.assertIs(relay._ysp_client(), relay._ysp_client(), "同族复用同一客户端")

    def test_configure_switches_and_drops_cached_client(self):
        relay = self._relay(ysp_ip_mode="auto")
        before = relay._ysp_client()
        relay.configure(ysp_ip_mode="ipv6")
        after = relay._ysp_client()
        self.assertIsNot(before, after)
        self.assertEqual(after.ip_mode, "ipv6")

    def test_same_mode_keeps_client(self):
        relay = self._relay(ysp_ip_mode="ipv4")
        before = relay._ysp_client()
        relay.configure(ysp_ip_mode="ipv4")
        self.assertIs(before, relay._ysp_client())

    def test_unknown_value_is_ignored(self):
        relay = self._relay(ysp_ip_mode="ipv4")
        relay.configure(ysp_ip_mode="bogus")
        self.assertEqual(relay._ysp_client().ip_mode, "ipv4")


if __name__ == "__main__":
    unittest.main()
