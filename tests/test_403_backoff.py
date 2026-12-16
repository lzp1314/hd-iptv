"""方案 1：连续 403 时的退避与减负（2026-12-16）。

覆盖四件事：
1. 央视频出口熔断按阶梯冷却（30 秒 → 1 → 2 → 5 → 10 分钟），成功一次清零；
2. play_info 403/429 立刻报 YspRateLimited，resolve 不再换轮次连换票；
3. relay 主备都 403 的冷却同样按阶梯拉长，拿到有效清单后清零；
4. 换台预热默认关闭（settings / config 模板）。

不联网，全部 mock。
"""

from __future__ import annotations

import os
import time
import unittest
from pathlib import Path
from unittest import mock

from iptvhd import ysp
from iptvhd.net import Response
from iptvhd.relay import Relay
from iptvhd.settings import Settings

_PLAYLIST = (
    b"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:5\n"
    b"#EXT-X-MEDIA-SEQUENCE:100\n#EXTINF:5.0,\nseg/100.ts\n#EXTINF:5.0,\nseg/101.ts\n"
)


class YspDenyScheduleTest(unittest.TestCase):
    def setUp(self):
        ysp.reset_deny()

    def tearDown(self):
        ysp.reset_deny()

    def _trip(self):
        for _ in range(ysp._DENY_STREAK):
            ysp.note_denied()

    def test_cooldown_escalates_and_caps_at_ten_minutes(self):
        for want in (30.0, 60.0, 120.0, 300.0, 600.0, 600.0):
            before = time.time()
            self._trip()
            self.assertTrue(ysp.denied())
            remain = ysp._deny_until - before
            self.assertGreaterEqual(remain, want - 1.0, f"应为 {want} 秒档")
            self.assertLessEqual(remain, want + 1.0, f"应为 {want} 秒档")

    def test_success_resets_escalation(self):
        self._trip()
        self._trip()
        self.assertEqual(ysp._deny_trips, 2)
        ysp.note_ok()
        self.assertEqual(ysp._deny_trips, 0)
        before = time.time()
        self._trip()
        self.assertLessEqual(ysp._deny_until - before, 31.0, "成功后应回到 30 秒档")

    def test_play_info_403_raises_rate_limited(self):
        client = mock.Mock()
        client.get.return_value = Response(url="u", status=403, body=b"", headers={})
        with mock.patch.object(ysp, "pace", lambda *a, **k: None):
            with self.assertRaises(ysp.YspRateLimited):
                ysp.play_info("1", "2", "fhd", client, ip_mode="auto")

    def test_resolve_stops_after_rate_limited_instead_of_burning_tickets(self):
        calls: list[str] = []

        def fake_play_info(cnlid, livepid, defn="fhd", client=None,
                           ip_mode="auto"):
            calls.append(ip_mode)
            raise ysp.YspRateLimited("接口限流（403）")

        client = mock.Mock()
        with mock.patch.object(ysp, "play_info", fake_play_info), \
             mock.patch.object(ysp.time, "sleep", lambda *a, **k: None):
            with self.assertRaises(ysp.YspError):
                ysp.resolve("1", "2", "fhd", client, attempts=3, pause=0)
        self.assertEqual(calls, ["auto"], "接口 403 后不该再换轮次连换票")
        client.get.assert_not_called()


class RelayForbiddenScheduleTest(unittest.TestCase):
    YSP = "https://live-dtocnc-cdn.ysp.cctv.cn/T/i.m3u8"

    def _relay(self) -> Relay:
        return Relay(lambda slug: (self.YSP, "qqlive"), warm=False)

    def test_cooldown_escalates_per_consecutive_403(self):
        relay = self._relay()
        for want in (30.0, 60.0, 120.0, 300.0, 600.0, 600.0):
            before = time.time()
            relay._cool_all_forbidden("cctv1")
            remain = relay._forbidden_until - before
            self.assertGreaterEqual(remain, want - 1.0, f"应为 {want} 秒档")
            self.assertLessEqual(remain, want + 1.0, f"应为 {want} 秒档")
            self.assertGreaterEqual(relay._next_try["cctv1"] - before, want - 1.0)

    def test_success_resets_escalation(self):
        class _R(Relay):
            def _fetch(self, url, ua, *, timeout=None):  # noqa: ANN001 - 测试替身
                return 200, {}, _PLAYLIST, url

        relay = _R(lambda slug: (self.YSP, "qqlive"), warm=False)
        relay._cool_all_forbidden("cctv1")
        relay._cool_all_forbidden("cctv1")
        self.assertEqual(relay._forbidden_trips, 2)
        # 模拟冷却期已过（_cool_all_forbidden 同时会把该台的 _next_try 推后）
        relay._next_try["cctv1"] = 0.0
        text, _base = relay._fetch_raw("cctv1")
        self.assertIn("#EXTM3U", text)
        self.assertEqual(relay._forbidden_trips, 0, "拿到有效清单后阶梯应清零")


class WarmDefaultOffTest(unittest.TestCase):
    def test_settings_default_is_off(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            s = Settings(root=Path("."), data={})
            self.assertFalse(s.warm_next)

    def test_panel_wins_over_env_zero(self):
        """面板勾选必须压过 compose 默认注入的 HDIPTV_WARM_NEXT=0。"""
        with mock.patch.dict(os.environ, {"HDIPTV_WARM_NEXT": "0"}, clear=True):
            s = Settings(root=Path("."), data={}, panel={"warm_next": True})
            self.assertTrue(s.warm_next)

    def test_panel_unchecked_overrides_env_one(self):
        with mock.patch.dict(os.environ, {"HDIPTV_WARM_NEXT": "1"}, clear=True):
            s = Settings(root=Path("."), data={}, panel={"warm_next": False})
            self.assertFalse(s.warm_next)

    def test_panel_value_is_coerced_to_bool(self):
        from iptvhd.settings import coerce_panel

        self.assertEqual(coerce_panel({"warm_next": "1"}), {"warm_next": True})
        self.assertEqual(coerce_panel({"warm_next": False}), {"warm_next": False})

    def test_defaults_config_is_off(self):
        from iptvhd.settings import DEFAULTS_DIR

        text = (DEFAULTS_DIR / "config.toml").read_text(encoding="utf-8")
        self.assertIn("warm_next = false", text)


    def test_old_config_with_warm_true_is_migrated_off(self):
        """宿主机挂载的旧 config.toml 里 warm_next = true 必须迁成 false。

        优先级是 env > config.toml > 代码默认。老用户 compose 没传
        HDIPTV_WARM_NEXT，旧配置里的 true 会挡在代码默认值前面。
        """
        import tempfile

        from iptvhd.settings import upgrade_config

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text("[relay]\nwarm_next = true\n", encoding="utf-8")
            self.assertTrue(upgrade_config(path))
            self.assertIn("warm_next = false", path.read_text(encoding="utf-8"))
            self.assertFalse(upgrade_config(path), "已是新值不该再写盘")


if __name__ == "__main__":
    unittest.main()
