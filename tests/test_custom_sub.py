"""自选订阅预设（?sub=）+ 每模块「进主订阅」勾选。

规则（v0.11.33 起）：
- 主订阅（/playlist.m3u、/txt）只输出「进主订阅」勾上的模块（默认全部，老行为）；
- 取消「进主订阅」的模块照常采集，不进主订阅，只供自选预设订阅；
- 自选订阅链接只认 ``/playlist.m3u?sub=<预设id>``：服务端按 id 查 panel.json
  里的预设，预设删除后链接立即 404；旧的 ``?mod=`` 手选链接停用；
- 预设 {id, name, mods} 存 panel.json，可多组互不影响；
- 预设订阅只从已采集数据里按模块过滤，不受模块开关 / 「进主订阅」影响，
  但隐藏台、停用自定义源、少儿动画轮播子开关照常生效。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from iptvhd import custom
from iptvhd.service import State, make_handler
from iptvhd.settings import coerce_panel, load_settings, module_token, token_module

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
        _row("CCTV-1", "湖北移动源", source="运营商官方源"),
        _row("CCTV-1", "央视频", source="综合频道"),
        _row("CCTV-2", "官方直连", source="官方直连"),
        _row("浙江卫视", "本省官方源", source="本省自动源"),
        _row("CCTV-14", "少儿频道", source="少儿频道"),
        _row("海绵宝宝", "少儿频道", source="少儿频道"),
        _row("湖北卫视", CUSTOM_NAME, custom=True, source=CUSTOM_NAME),
    ],
}


class TestModuleToken(unittest.TestCase):
    def test_builtin_and_kids_short_keys(self):
        self.assertEqual(module_token("运营商官方源"), "official")
        # 官方直连已并入第三方聚合源，短键统一为 agg
        self.assertEqual(module_token("官方直连"), "agg")
        self.assertEqual(module_token("第三方聚合源"), "agg")
        self.assertEqual(module_token("本省官方源"), "local")
        self.assertEqual(module_token("本省自动源"), "local")
        self.assertEqual(module_token("央视频"), "ysp")
        self.assertEqual(module_token("咪咕视频"), "migu")
        self.assertEqual(module_token("聚合源-多线路"), "agg")
        self.assertEqual(module_token("少儿频道"), "kids")
        self.assertEqual(module_token("浙江广电"), "x:浙江广电")

    def test_token_to_module(self):
        self.assertEqual(token_module("official"), "湖北移动源")
        # 旧展示名「运营商官方源」自动归一到新名「湖北移动源」
        self.assertEqual(token_module("运营商官方源"), "湖北移动源")
        self.assertEqual(token_module("x:运营商官方源"), "湖北移动源")
        # direct 是旧「官方直连」的短键，保留为别名：旧预设照旧可用，落到聚合源整组
        self.assertEqual(token_module("direct"), "第三方聚合源")
        self.assertEqual(token_module("agg"), "第三方聚合源")
        self.assertEqual(token_module("官方直连"), "第三方聚合源")
        self.assertEqual(token_module("local"), "本省官方源")
        self.assertEqual(token_module("kids"), "少儿频道")
        self.assertEqual(token_module("x:浙江广电"), "浙江广电")
        # 直接写中文模块名也认（方便手改预设里的 mods）
        self.assertEqual(token_module("央视频"), "央视频")
        self.assertEqual(token_module(""), "")


class TestPanelCoerce(unittest.TestCase):
    def test_main_exclude_cleaned_and_normalized(self):
        # 旧名「官方直连」/ 底层源名「聚合源-多线路」都归一到第三方聚合源
        out = coerce_panel({"main_exclude": ["聚合源-多线路", " 少儿频道 ", "", 42, "少儿频道"]})
        self.assertEqual(out["main_exclude"], ["少儿频道", "第三方聚合源"])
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

    def _set_presets(self, presets: list[dict]) -> None:
        self._post("/api/settings", {"custom_subs": presets})

    def _preset(self, pid: str, mods: list[str], name: str = "") -> dict:
        return {"id": pid, "name": name or f"预设{pid}", "mods": mods}

    def test_main_contains_all_by_default(self):
        code, text = self._m3u()
        self.assertEqual(code, 200)
        for name in ("CCTV-1", "CCTV-2", "浙江卫视", "CCTV-14", "海绵宝宝", "湖北卫视"):
            self.assertIn(f'"{name}"', text)

    def test_preset_link_filters_module(self):
        self._set_presets([self._preset("p1", ["kids"], "只看少儿")])
        code, text = self._m3u("?sub=p1")
        self.assertEqual(code, 200)
        self.assertIn("CCTV-14", text)
        self.assertIn("海绵宝宝", text)
        self.assertNotIn("湖北卫视", text)
        self.assertNotIn("CCTV-2", text)
        # 主订阅不受影响，重新拉一次主链接仍含所有模块
        code, main = self._m3u()
        self.assertEqual(code, 200)
        self.assertIn("湖北卫视", main)

    def test_preset_link_multi_modules(self):
        self._set_presets([self._preset("p1", ["official", "ysp"])])
        code, text = self._m3u("?sub=p1")
        self.assertEqual(code, 200)
        self.assertIn("CCTV-1", text)
        self.assertNotIn("CCTV-14", text)
        self.assertNotIn("湖北卫视", text)
        # 两个模块分组都在：官方源 1 台 + 央视频 1 台，同一频道名出现两次
        self.assertEqual(text.count('tvg-name="CCTV-1"'), 2)

    def test_preset_supports_new_modules_and_custom_names(self):
        self._set_presets([
            self._preset("p1", [module_token(CUSTOM_NAME)]),
            self._preset("p2", ["direct", "local"]),
            self._preset("p3", ["少儿频道"]),
        ])
        code, text = self._m3u("?sub=p1")
        self.assertEqual(code, 200)
        self.assertIn("湖北卫视", text)
        self.assertNotIn("CCTV-14", text)
        code, text = self._m3u("?sub=p2")
        self.assertEqual(code, 200)
        # p2 里 direct 是旧「官方直连」短键，现在落到第三方聚合源整组；
        # 结果文件里那条旧 group「官方直连」也归一后照常输出
        self.assertIn("CCTV-2", text)
        self.assertIn("浙江卫视", text)      # 本省官方源
        self.assertNotIn("CCTV-14", text)
        # 旧预设里直接写中文模块名也认
        code, text = self._m3u("?sub=p3")
        self.assertEqual(code, 200)
        self.assertIn("CCTV-14", text)

    def test_old_mod_link_is_rejected(self):
        code, body = self._m3u("?mod=kids")
        self.assertEqual(code, 404)
        data = json.loads(body)
        self.assertIn("预设", data.get("error", ""))
        self.assertIn("?sub=", data.get("hint", ""))
        # /txt 同样不再接受 ?mod=
        code, body = self._get("/txt?mod=kids")
        self.assertEqual(code, 404)
        self.assertIn("预设", json.loads(body).get("error", ""))

    def test_deleted_preset_link_immediately_404(self):
        self._set_presets([
            self._preset("p1", ["kids"], "只看少儿"),
            self._preset("p2", ["ysp"], "只看央视频"),
        ])
        code, text = self._m3u("?sub=p1")
        self.assertEqual(code, 200)
        self.assertIn("CCTV-14", text)
        # 删除 p1，保留 p2
        self._set_presets([self._preset("p2", ["ysp"], "只看央视频")])
        code, body = self._m3u("?sub=p1")
        self.assertEqual(code, 404)
        self.assertIn("预设不存在或已删除", json.loads(body).get("error", ""))
        code, body = self._get("/txt?sub=p1")
        self.assertEqual(code, 404)
        # 没删的 p2 照常可用
        code, text = self._m3u("?sub=p2")
        self.assertEqual(code, 200)
        self.assertEqual(text.count('tvg-name="CCTV-1"'), 1)
        self.assertNotIn("CCTV-14", text)

    def test_unknown_preset_returns_404(self):
        code, body = self._m3u("?sub=nope")
        self.assertEqual(code, 404)
        self.assertIn("预设不存在或已删除", json.loads(body).get("error", ""))

    def test_edited_preset_link_content_follows(self):
        self._set_presets([self._preset("p1", ["kids"], "组合")])
        code, text = self._m3u("?sub=p1")
        self.assertEqual(code, 200)
        self.assertIn("CCTV-14", text)
        # 同一个预设改成「央视频」：链接不变，内容跟着变
        self._set_presets([self._preset("p1", ["ysp"], "组合")])
        code, text = self._m3u("?sub=p1")
        self.assertEqual(code, 200)
        self.assertNotIn("CCTV-14", text)
        self.assertEqual(text.count('tvg-name="CCTV-1"'), 1)
        self.assertNotIn("湖北卫视", text)

    def test_main_exclude_hides_from_main_but_preset_still_works(self):
        self._post("/api/settings", {"main_exclude": ["少儿频道"]})
        self._set_presets([self._preset("p1", ["kids"])])
        code, main = self._m3u()
        self.assertEqual(code, 200)
        self.assertNotIn("CCTV-14", main)
        self.assertNotIn("海绵宝宝", main)
        self.assertIn("湖北卫视", main)
        # /txt 与主订阅同一口径
        code, txt = self._get("/txt")
        self.assertEqual(code, 200)
        self.assertNotIn("CCTV-14", txt)
        # 自选预设不受「进主订阅」勾选影响
        code, kids = self._m3u("?sub=p1")
        self.assertEqual(code, 200)
        self.assertIn("CCTV-14", kids)
        # /txt 也认预设链接
        code, kids_txt = self._get("/txt?sub=p1")
        self.assertEqual(code, 200)
        self.assertIn("CCTV-14", kids_txt)
        self.assertNotIn("湖北卫视", kids_txt)
        # 面板「我的频道」/统计仍保留该模块数据（只影响主链接输出）
        code, chans = self._get("/api/channels")
        self.assertEqual(code, 200)
        self.assertIn("CCTV-14", chans)

    def test_all_excluded_returns_404_with_hint(self):
        self._post("/api/settings", {
            "main_exclude": ["运营商官方源", "官方直连", "本省官方源", "央视频", "少儿频道", CUSTOM_NAME],
        })
        self._set_presets([self._preset("p1", ["kids"])])
        code, body = self._m3u()
        self.assertEqual(code, 404)
        data = json.loads(body)
        self.assertIn("主订阅未包含任何模块", data.get("error", ""))
        self.assertIn("进主订阅", data.get("hint", ""))
        # 预设链接仍可用
        code, kids = self._m3u("?sub=p1")
        self.assertEqual(code, 200)
        self.assertIn("CCTV-14", kids)

    def test_preset_ignores_disabled_module_switch(self):
        self._post("/api/settings", {"disabled_modules": ["央视频"]})
        self._set_presets([self._preset("p1", ["ysp"])])
        code, main = self._m3u()
        self.assertEqual(code, 200)
        self.assertEqual(main.count('tvg-name="CCTV-1"'), 1)  # 央视频那条被摘，官方源还在
        # 预设按已采集数据输出，不受模块采集开关影响
        code, ysp = self._m3u("?sub=p1")
        self.assertEqual(code, 200)
        self.assertEqual(ysp.count('tvg-name="CCTV-1"'), 1)

    def test_preset_empty_module_returns_404(self):
        self._set_presets([self._preset("p1", ["migu"])])
        code, body = self._m3u("?sub=p1")
        self.assertEqual(code, 404)
        self.assertIn("自选订阅没有可用频道", json.loads(body).get("error", ""))

    def test_hidden_and_cartoon_switch_still_apply(self):
        self._post("/api/settings", {"hidden": ["海绵宝宝"], "kids_cartoons": False})
        self._set_presets([self._preset("p1", ["kids"])])
        code, kids = self._m3u("?sub=p1")
        self.assertEqual(code, 200)
        self.assertIn("CCTV-14", kids)
        self.assertNotIn("海绵宝宝", kids)

    def test_disabled_custom_source_still_dropped_from_preset(self):
        custom.save(self.settings, [
            custom.CustomSource(name=CUSTOM_NAME, lines="湖北卫视,http://up.invalid/x.m3u8",
                                enabled=False),
        ])
        self._set_presets([self._preset("p1", [module_token(CUSTOM_NAME)])])
        code, body = self._m3u("?sub=p1")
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
        code, kids = self._m3u("?sub=p1")
        self.assertEqual(code, 200)
        self.assertIn("CCTV-14", kids)
        self.assertNotIn("湖北卫视", kids)
        code, top = self._m3u("?sub=p2")
        self.assertEqual(code, 200)
        self.assertNotIn("CCTV-14", top)

    def test_module_catalog_exposes_key_and_in_main(self):
        self._post("/api/settings", {"main_exclude": ["少儿频道"]})
        code, body = self._get("/api/status")
        self.assertEqual(code, 200)
        cat = json.loads(body)["settings"]["modules"]
        keys = {b["name"]: b["key"] for b in cat["builtins"]}
        self.assertEqual(keys["湖北移动源"], "official")
        self.assertNotIn("运营商官方源", keys)   # v0.11.37 改名，旧名不再单独出现
        self.assertEqual(keys["第三方聚合源"], "agg")
        self.assertNotIn("官方直连", keys)   # 已并入第三方聚合源，不再单列卡片
        self.assertEqual(keys["本省官方源"], "local")
        self.assertEqual(keys["央视频"], "ysp")
        self.assertFalse(cat["kids"]["in_main"])
        self.assertTrue(all(b["in_main"] for b in cat["builtins"]))
        local = next(b for b in cat["builtins"] if b["name"] == "本省官方源")
        self.assertIn("local", local)
        self.assertIn("state", local["local"])
        self.assertIn("available", local)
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
