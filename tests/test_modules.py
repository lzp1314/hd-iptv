"""数据源模块化：每个源独立成组，开关同时控制采集与订阅输出。

要点：
- 面板关掉的模块不参与采集，但仍在清单里（能重新打开）；
- 订阅按请求现拼时按同样的名字整组摘掉，不用等下一轮更新；
- 同一个台在不同模块里各用一个频道级地址，换线不串组。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from iptvhd.models import Channel, Stream
from iptvhd.pipeline import load_sources
from iptvhd.settings import Settings, coerce_panel, load_settings

WEB = Path(__file__).resolve().parent.parent / "web"


def project(disabled: list[str] | None = None) -> Settings:
    tmp = Path(tempfile.mkdtemp())
    (tmp / "config").mkdir()
    (tmp / "config" / "sources.toml").write_text(
        '[[source]]\nname = "源A"\ntype = "local"\npath = "a.txt"\nenabled = true\n'
        '[[source]]\nname = "源B"\ntype = "subscription"\nurl = "http://127.0.0.1/x"\nenabled = true\n',
        encoding="utf-8",
    )
    if disabled is not None:
        (tmp / "config" / "panel.json").write_text(
            json.dumps({"disabled_modules": disabled}), encoding="utf-8"
        )
    return load_settings(tmp)


class TestModuleSettings(unittest.TestCase):
    def test_panel_value_is_cleaned(self):
        out = coerce_panel({"disabled_modules": ["源B", " 源A ", "源B", "", 42]})
        self.assertEqual(out["disabled_modules"], ["源A", "源B"])
        # 逗号串也能收，前端两种提交形态都认
        self.assertEqual(
            coerce_panel({"disabled_modules": "源A,源B"})["disabled_modules"],
            ["源A", "源B"],
        )

    def test_module_disabled_matches_exact_name(self):
        s = project(["源B"])
        self.assertTrue(s.module_disabled("源B"))
        self.assertFalse(s.module_disabled("源A"))
        # 前缀不能误伤：名字相近的两个源是两回事
        self.assertFalse(s.module_disabled("源B备用"))
        self.assertFalse(project().module_disabled("源B"))

    def test_disabled_source_is_kept_but_not_collected(self):
        s = project(["源B"])
        sources = load_sources(s)
        self.assertEqual([x["name"] for x in sources if x["enabled"]], ["源A"])
        # 关掉的仍在清单里，面板才能列出并重新打开
        self.assertEqual({x["name"] for x in sources}, {"源A", "源B"})

    def test_custom_sources_are_not_listed_again_in_more_sources(self):
        """自定义源有专属卡片，不能再在「更多源」里重复出现同一个开关。

        以前两处都有：卡片上关掉它，折叠区里那个勾还亮着，用户以为没生效。
        总数仍要算上这张卡，否则加一条源「共 N 个模块」反而不动。
        """
        from iptvhd import custom as custom_store
        from iptvhd.service import _module_catalog

        s = project()
        custom_store.save(s, [
            custom_store.CustomSource(name="本地组播", url="http://192.168.1.10:7080/x.m3u"),
            custom_store.CustomSource(name="停用的", url="http://192.168.1.10:7080/y.m3u",
                                      enabled=False),
        ])
        catalog = _module_catalog(s)
        names = {o["name"] for o in catalog["others"]}
        self.assertNotIn("本地组播", names)
        self.assertNotIn("停用的", names)
        # ledgers 是 v0.11.29 起附带的「上次运行台账」，没有结果时为空字典；
        # items 是 v0.11.31 起给「进主订阅」/自选订阅用的清单（含短键与 in_main）
        self.assertEqual(catalog["custom"], {
            "count": 2,
            "enabled": 1,
            "items": [
                {"name": "本地组播", "key": "x:本地组播", "in_main": True, "enabled": True},
                {"name": "停用的", "key": "x:停用的", "in_main": True, "enabled": False},
            ],
            "ledgers": {},
        })

    def test_catalog_lists_disabled_module_as_off(self):
        from iptvhd.service import _module_catalog

        catalog = _module_catalog(project(["源B"]))
        rows = {x["name"]: x for x in catalog["others"]}
        self.assertEqual(set(rows), {"源A", "源B"})
        self.assertTrue(rows["源A"]["enabled"])
        self.assertFalse(rows["源B"]["enabled"])

    def test_builtin_module_members_are_folded_into_one_switch(self):
        from iptvhd.settings import BUILTIN_MODULES, display_module, module_members

        # 湖北移动源（底层源名仍是「运营商官方源」，旧展示名自动归一）；官方直连并入「第三方聚合源」
        self.assertEqual(display_module("湖北移动源"), "湖北移动源")
        self.assertEqual(display_module("运营商官方源"), "湖北移动源")
        self.assertEqual(display_module("官方直连"), "第三方聚合源")
        self.assertEqual(display_module("本省自动源"), "本省官方源")
        self.assertEqual(display_module("本省官方源"), "本省官方源")
        # 移动IPTV-本省专用（默认关闭）不再塞进内置组，留在「更多源」单独开关
        self.assertEqual(display_module("移动IPTV-本省专用"), "移动IPTV-本省专用")
        # 四条聚合源 + 官方直连并进第三方聚合源，央视频两个源仍归并
        self.assertEqual(display_module("聚合源-精简线路"), "第三方聚合源")
        self.assertEqual(display_module("聚合源-多线路"), "第三方聚合源")
        self.assertEqual(display_module("央视官方"), "央视频")
        self.assertEqual(display_module("咪咕视频"), "咪咕视频")
        # 非内置源原样返回
        self.assertEqual(display_module("浙江广电"), "浙江广电")
        self.assertEqual(module_members("湖北移动源"), ("运营商官方源",))
        self.assertIn("官方直连", module_members("第三方聚合源"))
        self.assertEqual(list(BUILTIN_MODULES), [
            "湖北移动源", "央视频", "本省官方源", "咪咕视频", "第三方聚合源",
        ])

    def test_catalog_exposes_builtins_and_folds_members(self):
        from iptvhd.service import _module_catalog

        # 最小工程没有内置模块的底层源，内置卡片仍要列出（关着），
        # 脚本里注入的源按展示名归组，不重复出现在「更多源」。
        catalog = _module_catalog(project())
        self.assertEqual(
            [b["name"] for b in catalog["builtins"]],
            ["湖北移动源", "央视频", "本省官方源", "咪咕视频", "第三方聚合源"],
        )
        names = {o["name"] for o in catalog["others"]}
        self.assertNotIn("源A", {m for b in catalog["builtins"] for m in b["members"]})

    def test_builtin_switch_disables_all_its_members(self):
        # 关掉展示模块名，它下面所有底层源在采集层都算关；其它模块不受牵连
        s = project(["运营商官方源"])
        self.assertTrue(s.module_disabled("运营商官方源"))
        self.assertFalse(s.module_disabled("官方直连"))
        self.assertFalse(s.module_disabled("聚合源-多线路"))
        self.assertFalse(s.module_disabled("本省官方源"))
        # 旧配置里关的是原独立模块名「官方直连」：归一到第三方聚合源，整组一起关
        s2 = project(["官方直连"])
        self.assertTrue(s2.module_disabled("官方直连"))
        self.assertTrue(s2.module_disabled("第三方聚合源"))
        self.assertTrue(s2.module_disabled("聚合源-多线路"))
        self.assertFalse(s2.module_disabled("运营商官方源"))
        s3 = project(["本省自动源"])
        self.assertTrue(s3.module_disabled("本省官方源"))
        self.assertFalse(s3.module_disabled("运营商官方源"))


class TestModuleOrder(unittest.TestCase):
    """模块卡片拖拽排序：默认顺序 + panel.json 的 module_order 自定义顺序。"""

    DEFAULT = [
        "湖北移动源", "央视频", "本省官方源", "咪咕视频", "少儿频道", "第三方聚合源",
    ]

    def test_default_order_puts_kids_before_aggregate(self):
        from iptvhd.settings import default_module_order

        self.assertEqual(default_module_order(), self.DEFAULT)

    def test_order_modules_ignores_unknown_and_appends_missing(self):
        from iptvhd.settings import order_modules

        names = ["A", "B", "C", "D"]
        self.assertEqual(order_modules(names, ["C", "A"]), ["C", "A", "B", "D"])
        self.assertEqual(order_modules(names, ["X", "C", "C", "", None]), ["C", "A", "B", "D"])
        self.assertEqual(order_modules(names, []), names)
        self.assertEqual(order_modules(names, None), names)
        # 保存的顺序里有已删除的模块：忽略它，其它模块一个不丢
        self.assertEqual(order_modules(names, ["D", "已下线", "B"]), ["D", "B", "A", "C"])

    def test_coerce_panel_cleans_module_order(self):
        out = coerce_panel({"module_order": [" 央视频 ", "央视频", "", 42, "少儿频道"]})
        self.assertEqual(out["module_order"], ["央视频", "少儿频道"])
        self.assertEqual(coerce_panel({"module_order": "bad"})["module_order"], [])
        many = coerce_panel({"module_order": [f"m{i}" for i in range(60)]})["module_order"]
        self.assertEqual(len(many), 32)

    def test_saved_order_applies_to_catalog_and_settings(self):
        from iptvhd.service import _module_catalog

        s = project()
        self.assertEqual(s.module_order, [])
        self.assertEqual(_module_catalog(s)["order"], self.DEFAULT)
        self.assertEqual([b["name"] for b in _module_catalog(s)["builtins"]], [
            "湖北移动源", "央视频", "本省官方源", "咪咕视频", "第三方聚合源",
        ])
        s.panel["module_order"] = ["第三方聚合源", "少儿频道", "央视频", "已不存在的模块"]
        cat = _module_catalog(s)
        # 内置卡片按保存顺序排；少儿频道数据在 catalog["kids"]，不出现在 builtins 里
        self.assertEqual([b["name"] for b in cat["builtins"]], [
            "第三方聚合源", "央视频", "湖北移动源", "本省官方源", "咪咕视频",
        ])
        # order 是前端排卡片用的完整顺序（含少儿频道），未知名字被丢掉、没列到的补在后面
        self.assertEqual(cat["order"], [
            "第三方聚合源", "少儿频道", "央视频", "湖北移动源", "本省官方源", "咪咕视频",
        ])

    def test_write_panel_persists_order_and_reload_keeps_it(self):
        from iptvhd.service import _module_catalog
        from iptvhd.settings import write_panel

        s = project()
        write_panel(s.panel_path, {"module_order": ["咪咕视频", "运营商官方源"]})
        reloaded = load_settings(s.root)
        self.assertEqual(reloaded.module_order, ["咪咕视频", "湖北移动源"])
        # 旧名写进 panel.json 也会自动归一到新名
        self.assertEqual(
            [b["name"] for b in _module_catalog(reloaded)["builtins"]][:2],
            ["咪咕视频", "湖北移动源"],
        )
        self.assertEqual(_module_catalog(reloaded)["order"][:2], ["咪咕视频", "湖北移动源"])
        # 只提交顺序不会顺手清掉 panel.json 里的其它项
        write_panel(s.panel_path, {"hidden": ["某台"]})
        again = load_settings(s.root)
        self.assertEqual(again.module_order, ["咪咕视频", "湖北移动源"])
        self.assertEqual(again.panel_get("hidden"), ["某台"])
        # 恢复默认：空列表 = 回到默认顺序
        write_panel(s.panel_path, {"module_order": []})
        back = load_settings(s.root)
        self.assertEqual(_module_catalog(back)["order"], self.DEFAULT)


class TestSubscriptionFilter(unittest.TestCase):
    def test_disabled_module_disappears_from_subscription(self):
        from iptvhd.service import _module_visible

        channels = [
            Channel(name="CCTV-1", group="咪咕视频", streams=[
                Stream(url="", slug="m:608807420", ok=True),
            ]),
            Channel(name="CCTV-1", group="运营商官方源", streams=[
                Stream(url="http://[2409:abc]/live.m3u8", ok=True),
            ]),
        ]
        kept = _module_visible(channels, project(["咪咕视频"]))
        self.assertEqual([c.group for c in kept], ["运营商官方源"])
        # 没关任何模块时一个都不动
        self.assertEqual(len(_module_visible(channels, project())), 2)

    def test_channel_address_is_unique_per_module(self):
        from iptvhd import writers
        from iptvhd.relay import channel_name, channel_slug

        slug_a = channel_slug("CCTV-1", "咪咕视频")
        slug_b = channel_slug("CCTV-1", "运营商官方源")
        self.assertNotEqual(slug_a, slug_b)
        # 展示名仍只是频道名，模块前缀不该漏到播放器看到的标题里
        self.assertEqual(channel_name(slug_a), "CCTV-1")
        self.assertEqual(channel_name(slug_b), "CCTV-1")

        def ch(group: str) -> Channel:
            return Channel(name="CCTV-1", group=group, streams=[
                Stream(url="http://up/a.m3u8", ok=True),
                Stream(url="http://up/b.m3u8", ok=True),
            ])

        text, _ = writers.render_m3u([ch("咪咕视频"), ch("运营商官方源")], relay_base="http://h")
        self.assertIn(f"/live/{slug_a}.m3u8", text)
        self.assertIn(f"/live/{slug_b}.m3u8", text)


class TestPanel(unittest.TestCase):
    def test_module_view_and_controls_exist(self):
        html = (WEB / "index.html").read_text(encoding="utf-8")
        self.assertIn('data-view="modules"', html)
        for eid in ("modulePanel", "moduleList", "moduleStatus", "moduleNote", "btnModuleSave"):
            self.assertIn(f'id="{eid}"', html)
        js = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn('btnId === "btnModuleSave"', js)
        self.assertIn("payload.disabled_modules", js)

    def test_module_card_has_status_channels_and_config_button(self):
        js = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn("builtin-status", js)
        self.assertIn("builtin-chip", js)
        self.assertIn('data-config=', js)
        self.assertIn("openModuleModal", js)

    def test_modal_wider_and_copy_button_inline(self):
        """配置弹窗放大、订阅复制按钮跟输入框同一行。"""
        css = (WEB / "style.css").read_text(encoding="utf-8")
        self.assertIn("width: min(880px, 100%)", css)
        # 复制按钮与输入框同一行：nowrap + 按 order 排，不再换行掉下去
        self.assertIn(".subscribe-aside .url-row { flex-wrap: nowrap", css)
        self.assertIn(".subscribe-aside .url-row .btn { flex: none; order: 3; }", css)

    def test_card_wording_distinguishes_collected_from_listed(self):
        """开着却没台进列表时，卡片不能拿历史采集数冒充"抓到 N 个"，要催更新。"""
        js = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn("尚未进入列表，点「更新此源」", js)
        self.assertIn("还没抓到频道，点「更新此源」", js)
        # 弹窗空态同样要指路，而不是让人以为这些台已经能播
        self.assertIn("回到卡片点「更新此源」采集一次", js)

    def test_module_modal_and_channel_list_exist(self):
        html = (WEB / "index.html").read_text(encoding="utf-8")
        for eid in ("moduleModal", "moduleChannels", "moduleModalTitle", "btnModuleModalClose"):
            self.assertIn(f'id="{eid}"', html)
        css = (WEB / "style.css").read_text(encoding="utf-8")
        self.assertIn(".module-modal", css)
        self.assertIn(".chan-chip", css)
        # display:flex 会盖掉浏览器默认的 [hidden]{display:none}，
        # 必须有显式规则，否则点「关闭」设了 hidden 却仍显示。
        self.assertIn(".module-modal[hidden]", css)
        js = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn("modal.hidden = true", js)

    def test_datasource_layout_full_width_with_inline_subscribe(self):
        """数据源页全屏铺开，订阅地址常驻右侧，与原订阅页是同一批地址。"""
        html = (WEB / "index.html").read_text(encoding="utf-8")
        # 数据源页有左右分栏：模块区 + 订阅栏
        self.assertIn('class="module-layout"', html)
        self.assertIn('class="module-main"', html)
        self.assertIn('class="subscribe-aside"', html)
        for eid in ("subUrlM3u", "subUrlTxt", "subUrlEpg", "subUrlJson", "subEpgNote"):
            self.assertIn(f'id="{eid}"', html)
        # 复制按钮指向新地址栏
        for cid in ("subUrlM3u", "subUrlTxt", "subUrlEpg", "subUrlJson"):
            self.assertIn(f'data-copy="{cid}"', html)

        css = (WEB / "style.css").read_text(encoding="utf-8")
        self.assertIn(".module-layout", css)
        self.assertIn(".subscribe-aside", css)
        # 内容区不再限宽 1280：全屏铺开
        self.assertNotIn("max-width: 1280px", css)

        js = (WEB / "app.js").read_text(encoding="utf-8")
        # 订阅地址只剩模块页内联栏这一处
        for eid in ("subUrlM3u", "subUrlTxt", "subUrlEpg", "subUrlJson"):
            self.assertIn(f'{eid}:', js)

    def test_standalone_subscribe_page_removed_and_nav_renamed(self):
        """独立订阅页合并进「源数据与订阅地址」，导航与白名单都不再留 subscribe。"""
        html = (WEB / "index.html").read_text(encoding="utf-8")
        self.assertNotIn('id="subscribePanel"', html)
        self.assertNotIn('data-view="subscribe"', html)
        self.assertIn('data-view="modules">源数据与订阅地址</button>', html)
        # 状态页「复制订阅地址」按钮改跳合并后的模块页
        self.assertIn('data-goto="modules">复制订阅地址</button>', html)
        # .m3u 结尾的说明搬进了合并页的订阅栏
        self.assertIn("地址要以 <code>.m3u</code> 结尾", html)

        js = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertNotIn('"subscribe"', js)
        self.assertNotIn('urlM3u:', js)

    def test_module_card_has_update_source_button(self):
        """每个模块卡片有「更新此源」，关闭的模块禁用并提示先开开关。"""
        js = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn('data-update=', js)
        self.assertIn('class="builtin-update"', js)
        self.assertIn('disabled title="先打开开关再更新"', js)
        self.assertIn("async function updateOneModule", js)
        # 一步到位：先保存开关，再带模块名触发增量更新
        self.assertIn('saveSettings("btnModuleSave", "moduleNote")', js)
        self.assertIn("JSON.stringify({ module: name })", js)
        self.assertIn('$("subEpgNote")', js)


class TestModuleChannelSummary(unittest.TestCase):
    def test_channels_grouped_by_module_and_category(self):
        from iptvhd.service import _module_channels

        result = {"channels": [
            {"name": "CCTV-1 综合", "group": "央视频"},
            {"name": "湖南卫视", "group": "综合频道"},
            {"name": "CCTV-5 体育", "group": "咪咕视频"},
            {"name": "湖北卫视", "group": "运营商官方源"},
            {"name": "电影频道", "group": "咪咕视频"},
        ]}
        found = _module_channels(result)
        # 底层源名「综合频道」也是央视频的一员，归并到同一模块
        cctv = found["央视频"]
        self.assertEqual(cctv["total"], 2)
        self.assertEqual(cctv["groups"]["央视"], ["CCTV-1 综合"])
        self.assertEqual(cctv["groups"]["卫视"], ["湖南卫视"])
        self.assertEqual(found["咪咕视频"]["groups"]["央视"], ["CCTV-5 体育"])
        self.assertEqual(found["咪咕视频"]["groups"]["其它"], ["电影频道"])

    def test_channel_summary_survives_bad_result(self):
        from iptvhd.service import _module_channels, _module_catalog

        self.assertEqual(_module_channels(None), {})
        self.assertEqual(_module_channels({"channels": "坏数据"}), {})
        # 传了坏 result 的 catalog 仍要给四张卡片，字段齐全
        catalog = _module_catalog(project(), {"channels": "坏数据"})
        for m in catalog["builtins"]:
            self.assertEqual(m["channels"], {})
            self.assertEqual(m["count"], 0)

    def test_catalog_exposes_channel_fields(self):
        from iptvhd.service import _module_catalog

        result = {
            "channels": [{"name": "CCTV-1", "group": "央视频"}],
            "report": {"sources": [
                {"name": "综合频道", "count": 61},
                {"name": "咪咕视频", "count": 127},
            ]},
        }
        rows = {m["name"]: m for m in _module_catalog(project(), result)["builtins"]}
        self.assertEqual(rows["央视频"]["count"], 1)
        self.assertEqual(rows["央视频"]["collected"], 61)
        self.assertTrue(rows["央视频"]["configurable"])
        self.assertTrue(rows["咪咕视频"]["configurable"])
        self.assertFalse(rows["第三方聚合源"]["configurable"])


if __name__ == "__main__":
    unittest.main()
