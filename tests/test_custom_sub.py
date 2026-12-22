"""自选模块订阅 + 每模块「进主订阅」勾选。

对应 v0.11.31：
- 主订阅（/playlist.m3u、/txt）只输出「进主订阅」勾上的模块（默认全部，老行为）；
- 取消「进主订阅」的模块照常采集，不进主订阅，只在自选链接 ?mod=... 里可选；
- 自选链接只从已采集数据里按模块过滤，不受模块开关 / 「进主订阅」影响，
  但隐藏台、停用自定义源、少儿动画轮播子开关照常生效；
- 预设 {id, name, mods} 存 panel.json，可多组互不影响。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from iptvhd import custom
from iptvhd.service import State, _module_catalog, make_handler
from iptvhd.settings import (
    coerce_panel, load_settings, module_token, token_module,
)

CUSTOM_NAME = "补充源-联通IPTV"


def _row(name: str, group: str, custom: bool = False, source: str = "") -> dict:
    return {
        "name": name,
        "group": group,
        "streams": [
            {
                "url": f"http://up.invalid/{group}/{name}.m3u8",
                "slug": f"u:{group}:{name}",
                "grade": "1080P",
                "height": 1080,
                "source": source or group,
                "custom": custom,
                "direct": False,
            }
        ],
    }


RESULT = {
    "generated_at": "2026-12-22 14:00:00",
    "channels": [
        _row("CCTV-1", "运营商官方源", source="运营商官方源"),
        _row("CCTV-1", "央视频", source="综合频道"),
        _row("CCTV-14", "少儿频道", source="少儿频道"),
        _row("海绵宝宝", "少儿频道", source="少儿频道"),
        _row("湖北卫视", CUSTOM_NAME, custom=True, source=CUSTOM_NAME),
    ],
}


def _quote_tokens(tokens: list[str]) -> str:
    return ",".join(urllib.parse.quote(t, safe="") for t in tokens)


class TestModuleToken(unittest.TestCase):
    def test_builtin_and_kids_short_keys(self):
        self.assertEqual(module_token("运营商官方源"), "official")
        self.assertEqual(module_token("官方直连"), "official")
        self.assertEqual(module_token("央视频"), "ysp")
        self.assertEqual(module_token("咪咕视频"), "migu")
        self.assertEqual(module_token("聚合源-多线路"), "agg")
        self.assertEqual(module_token("少儿频道"), "kids")
        self.assertEqual(module_token("浙江广电"), "x:浙江广电")

    def test_token_to_module(self):
        self.assertEqual(token_module("official"), "运营商官方源")
        self.assertEqual(token_module("kids"), "少儿频道")
        self.assertEqual(token_module("x:浙江广电"), "浙江广电")
        # 直接写中文模块名也认（方便手改链接）
        self.assertEqual(token_module("央视频"), "央视频")
        self.assertEqual(token_module(""), "")


class TestPanelCoerce(unittest.TestCase):
    def test_main_exclude_cleaned_and_normalized(self):
        out = coerce_panel({"main_exclude": ["官方直连", " 少儿频道 ", "", 42, "少儿频道"]})
        self.assertEqual(out["main_exclude"], ["少儿频道", "运营商官方源"])
        self.assertEqual(coerce_panel({"main_exclude": []})["main_exclude"], [])

    def test_custom_subs_cleaned(self):
        out = coerce_panel({"custom_subs": [
            {"id": "a", "name": " 只看少儿 ", "mods": ["kids", "kids", ""]},
            {"name": "没模块", "mods": []},
            {"name": "", "mods": ["ysp"]},
            {"name": '带"引号\n换行', "mods": ["official", "x:浙江广电"]},
            "坏项",
        ]})
        got = out["custom_subs"]
        self.assertEqual([x["name"] for x in got], ["只看少儿", "带 引号 换行"])
        self.assertEqual(got[0]["mods"], ["kids"])
        self.assertEqual(got[1]["mods"], ["official", "x:浙江广电"])
        self.assertTrue(got[1]["id"])
        # 非列表直接清空
        self.assertEqual(coerce_panel({"custom_subs": "bad"})["custom_subs"], [])

    def test_custom_subs_max_and_unique_ids(self):
        items = [{"id": "same", "name": f"组{i}", "mods": ["kids"]} for i in range(30)]
        got = coerce_panel({"custom_subs": items})["custom_subs"]
        self.assertEqual(len(got), 20)
        self.assertEqual(len({x["id"] for x in got}), 20)


class TestCustomSubscriptionHttp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        (root / "config").mkdir()
        (root / "output").mkdir()
        for name in ("latest.json", "result.json"):
            (root / "output" / name).write_text(
                json.dumps(RESULT, ensure_ascii=False), encoding="utf-8"
            )
        os.environ.pop("HDIPTV_SECRET", None)
        self.addCleanup(os.environ.pop, "HDIPTV_SECRET", None)
        self.settings = load_settings(root)
        custom.save(self.settings, [
            custom.CustomSource(name=CUSTOM_NAME, lines="湖北卫视,http://up.invalid/x.m3u8",
                                enabled=True),
        ])
        self.state = State(self.settings)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.state))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def _get(self, path: str) -> tuple[int, str]:
        try:
            with urllib.request.urlopen(self.base + path, timeout=5) as r:
                return r.status, r.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")

    def _post(self, path: str, payload: dict) -> dict:
        req = urllib.request.Request(
            self.base + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read().decode("utf-8"))

    def _m3u(self, query: str = "") -> tuple[int, str]:
        return self._get("/playlist.m3u" + query)

    def test_main_contains_all_by_default(self):
        code, text = self._m3u()
        self.assertEqual(code, 200)
        for name in ("CCTV-1", "CCTV-14", "海绵宝宝", "湖北卫视"):
            self.assertIn(f'"{name}"', text)

    def test_custom_link_filters_module(self):
        code, text = self._m3u("?mod=kids")
        self.assertEqual(code, 200)
        self.assertIn("CCTV-14", text)
        self.assertIn("海绵宝宝", text)
        self.assertNotIn("湖北卫视", text)
        # 主订阅不受影响，重新拉一次主链接仍含所有模块
        code, main = self._m3u()
        self.assertEqual(code, 200)
        self.assertIn("湖北卫视", main)

    def test_custom_link_multi_modules(self):
        code, text = self._m3u("?mod=" + _quote_tokens(["official", "ysp"]))
        self.assertEqual(code, 200)
        self.assertIn("CCTV-1", text)
        self.assertNotIn("CCTV-14", text)
        self.assertNotIn("湖北卫视", text)
        # 两个模块分组都在：官方源 1 台 + 央视频 1 台，同一频道名出现两次
        self.assertEqual(text.count('tvg-name="CCTV-1"'), 2)

    def test_custom_link_supports_named_and_custom_source_tokens(self):
        code, text = self._m3u("?mod=" + _quote_tokens([module_token(CUSTOM_NAME)]))
        self.assertEqual(code, 200)
        self.assertIn("湖北卫视", text)
        self.assertNotIn("CCTV-14", text)
        # 直接写中文模块名也认
        code, text = self._m3u("?mod=" + urllib.parse.quote("少儿频道"))
        self.assertEqual(code, 200)
        self.assertIn("CCTV-14", text)

    def test_main_exclude_hides_from_main_but_custom_still_works(self):
        self._post("/api/settings", {"main_exclude": ["少儿频道"]})
        code, main = self._m3u()
        self.assertEqual(code, 200)
        self.assertNotIn("CCTV-14", main)
        self.assertNotIn("海绵宝宝", main)
        self.assertIn("湖北卫视", main)
        # /txt 与主订阅同一口径
        code, txt = self._get("/txt")
        self.assertEqual(code, 200)
        self.assertNotIn("CCTV-14", txt)
        # 自选订阅不受「进主订阅」勾选影响
        code, kids = self._m3u("?mod=kids")
        self.assertEqual(code, 200)
        self.assertIn("CCTV-14", kids)
        # 面板「我的频道」/统计仍保留该模块数据（只影响主链接输出）
        code, chans = self._get("/api/channels")
        self.assertEqual(code, 200)
        self.assertIn("CCTV-14", chans)

    def test_all_excluded_returns_404_with_hint(self):
        self._post("/api/settings", {
            "main_exclude": ["运营商官方源", "央视频", "少儿频道", CUSTOM_NAME],
        })
        code, body = self._m3u()
        self.assertEqual(code, 404)
        data = json.loads(body)
        self.assertIn("主订阅未包含任何模块", data.get("error", ""))
        self.assertIn("进主订阅", data.get("hint", ""))
        # 自选链接仍可用
        code, kids = self._m3u("?mod=kids")
        self.assertEqual(code, 200)
        self.assertIn("CCTV-14", kids)

    def test_custom_link_ignores_disabled_module_switch(self):
        self._post("/api/settings", {"disabled_modules": ["央视频"]})
        code, main = self._m3u()
        self.assertEqual(code, 200)
        self.assertNotIn("tvg-name=\"CCTV-1\"\n", main)  # 官方源那条还在，央视频那条被摘
        self.assertEqual(main.count('tvg-name="CCTV-1"'), 1)
        # 自选链接按已采集数据输出，不受模块采集开关影响
        code, ysp = self._m3u("?mod=ysp")
        self.assertEqual(code, 200)
        self.assertEqual(ysp.count('tvg-name="CCTV-1"'), 1)

    def test_custom_link_empty_module_returns_404(self):
        code, body = self._m3u("?mod=migu")
        self.assertEqual(code, 404)
        self.assertIn("自选订阅没有可用频道", json.loads(body).get("error", ""))

    def test_hidden_and_cartoon_switch_still_apply(self):
        self._post("/api/settings", {"hidden": ["海绵宝宝"], "kids_cartoons": False})
        code, kids = self._m3u("?mod=kids")
        self.assertEqual(code, 200)
        self.assertIn("CCTV-14", kids)
        self.assertNotIn("海绵宝宝", kids)

    def test_disabled_custom_source_still_dropped_from_custom_link(self):
        custom.save(self.settings, [
            custom.CustomSource(name=CUSTOM_NAME, lines="湖北卫视,http://up.invalid/x.m3u8",
                                enabled=False),
        ])
        code, body = self._m3u("?mod=" + _quote_tokens([module_token(CUSTOM_NAME)]))
        self.assertEqual(code, 404)
        self.assertIn("自选订阅没有可用频道", json.loads(body).get("error", ""))

    def test_presets_roundtrip_via_settings_api(self):
        presets = [
            {"id": "p1", "name": "只看少儿", "mods": ["kids"]},
            {"id": "p2", "name": "官方+央视频", "mods": ["official", "ysp"]},
        ]
        out = self._post("/api/settings", {"custom_subs": presets})
        self.assertEqual(out["settings"]["custom_subs"], presets)
        code, body = self._get("/api/status")
        self.assertEqual(code, 200)
        st = json.loads(body)["settings"]
        self.assertEqual(st["custom_subs"], presets)
        # 其它模块字段不受影响：默认 main_exclude 空
        self.assertEqual(st["main_exclude"], [])
        # 两个预设各自互不影响：对应链接只出各自模块
        code, kids = self._m3u("?mod=" + _quote_tokens(presets[0]["mods"]))
        self.assertEqual(code, 200)
        self.assertIn("CCTV-14", kids)
        self.assertNotIn("湖北卫视", kids)
        code, top = self._m3u("?mod=" + _quote_tokens(presets[1]["mods"]))
        self.assertEqual(code, 200)
        self.assertNotIn("CCTV-14", top)

    def test_module_catalog_exposes_key_and_in_main(self):
        self._post("/api/settings", {"main_exclude": ["少儿频道"]})
        code, body = self._get("/api/status")
        self.assertEqual(code, 200)
        cat = json.loads(body)["settings"]["modules"]
        keys = {b["name"]: b["key"] for b in cat["builtins"]}
        self.assertEqual(keys["央视频"], "ysp")
        self.assertEqual(keys["运营商官方源"], "official")
        self.assertFalse(cat["kids"]["in_main"])
        self.assertTrue(all(b["in_main"] for b in cat["builtins"]))
        self.assertEqual(cat["custom"]["items"][0]["key"], module_token(CUSTOM_NAME))
        self.assertTrue(cat["custom"]["items"][0]["in_main"])

    def test_old_config_without_new_fields_keeps_behavior(self):
        # 没写过 main_exclude / custom_subs 的老 panel.json：主订阅仍包含全部
        self.assertEqual(self.settings.main_exclude, [])
        self.assertEqual(self.settings.custom_subs, [])
        code, text = self._m3u()
        self.assertEqual(code, 200)
        self.assertIn("湖北卫视", text)


if __name__ == "__main__":
    unittest.main()
