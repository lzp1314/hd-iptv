"""「更多源」清理占位条目 + 默认源模板断言（v0.11.37）。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from iptvhd.settings import DEFAULTS_DIR, prune_demo_sources

LEGACY_SOURCES = '''# 采集源配置示例
[[source]]
name = "运营商官方源"
type = "local"
path = "iptvhd/defaults/hubei-mobile.m3u"
enabled = true

# ---------------- 通用模板：自己接一个平台 ----------------
# 说明文字
[[source]]
name = "示例：某省卫视"
type = "template"
url_template = "https://cdn.example.com/live/{code}.m3u8"
enabled = false

# ---------------- 订阅源 ----------------
[[source]]
name = "我的订阅"
type = "subscription"
url = ""
enabled = false

# ---------------- 本地文件 / 目录 ----------------
[[source]]
name = "本地源目录"
type = "local"
path = "config/local"
enabled = false

# ---------------- 通用 JSON 接口 ----------------
[[source]]
name = "示例JSON接口"
type = "api"
url = "https://example.com/api/channels?type=live"
enabled = false

# ---------------- 通用网页正则 ----------------
[[source]]
name = "示例网页抽取"
type = "webpage"
url = "https://example.com/live"
enabled = false

[[source]]
name = "我的自有源"
type = "subscription"
urls = ["https://my.example/list.m3u"]
enabled = true
'''


class PruneDemoSourcesTest(unittest.TestCase):
    def _write(self, text: str) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "sources.toml"
        path.write_text(text, encoding="utf-8")
        return path

    def test_removes_five_placeholders_and_keeps_others(self):
        path = self._write(LEGACY_SOURCES)
        self.assertTrue(prune_demo_sources(path))
        text = path.read_text(encoding="utf-8")
        for name in ("本地源目录", "我的订阅", "示例：某省卫视", "示例JSON接口", "示例网页抽取"):
            self.assertNotIn(f'name = "{name}"', text)
        # 内置与用户自有源保留
        self.assertIn('name = "运营商官方源"', text)
        self.assertIn('name = "我的自有源"', text)
        self.assertIn("my.example/list.m3u", text)
        self.assertIn("prune-demo-sources-v1", text)
        # 产物仍是合法 TOML 且能解析出两条源
        import tomllib

        data = tomllib.loads(text)
        self.assertEqual([x["name"] for x in data["source"]], ["运营商官方源", "我的自有源"])

    def test_only_runs_once(self):
        path = self._write(LEGACY_SOURCES)
        self.assertTrue(prune_demo_sources(path))
        first = path.read_text(encoding="utf-8")
        self.assertFalse(prune_demo_sources(path))
        self.assertEqual(path.read_text(encoding="utf-8"), first)

    def test_keeps_user_modified_placeholder(self):
        # 用户把「我的订阅」填了真实地址：不再匹配默认特征，不能删
        text = LEGACY_SOURCES.replace('name = "我的订阅"\ntype = "subscription"\nurl = ""',
                                      'name = "我的订阅"\ntype = "subscription"\nurl = "https://my/sub.m3u"')
        path = self._write(text)
        prune_demo_sources(path)
        out = path.read_text(encoding="utf-8")
        self.assertIn('name = "我的订阅"', out)
        self.assertIn("https://my/sub.m3u", out)
        # 其它仍是默认特征的占位照常清掉
        self.assertNotIn('name = "示例JSON接口"', out)

    def test_custom_minimal_file_untouched(self):
        text = '[[source]]\nname = "我的自有源"\ntype = "subscription"\nurl = "https://my.example/list.m3u"\n'
        path = self._write(text)
        self.assertFalse(prune_demo_sources(path))
        self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_default_template_has_no_placeholder_sources(self):
        import tomllib

        data = tomllib.loads((DEFAULTS_DIR / "sources.toml").read_text(encoding="utf-8"))
        names = [x["name"] for x in data["source"]]
        for gone in ("本地源目录", "我的订阅", "示例：某省卫视", "示例JSON接口", "示例网页抽取"):
            self.assertNotIn(gone, names)
        by = {x["name"]: x for x in data["source"]}
        self.assertIn("浙江广电", by)
        self.assertFalse(by["浙江广电"].get("enabled", True), "2A：浙江广电默认关闭")
        self.assertFalse(by["移动IPTV-本省专用"].get("enabled", True))
        self.assertIn("运营商官方源", by, "底层源名不变")


if __name__ == "__main__":
    unittest.main()
