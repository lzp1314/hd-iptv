"""自定义源停用 / 删除即时生效：不等下一轮重采，面板、统计、订阅同步摘掉。

以前的 bug：停用自定义源只改了 custom_sources.json，上一轮 result.json 里
还留着它的台，于是「我的频道」和顶部统计仍显示该分组，直到下次全量更新。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from iptvhd import custom
from iptvhd.service import State, make_handler
from iptvhd.settings import load_settings

CUSTOM_NAME = "补充源-联通IPTV"


def _row(name: str, group: str, custom: bool = False, source: str = "") -> dict:
    return {
        "name": name,
        "group": group,
        "streams": [
            {
                "url": f"http://up.invalid/{group}/{name}.m3u8",
                "slug": f"u:{name}",
                "grade": "1080P",
                "height": 1080,
                "source": source or group,
                "custom": custom,
                "direct": False,
            }
        ],
    }


RESULT = {
    "generated_at": "2026-12-18 17:15:00",
    "channels": [
        _row("央视一套", "央视频"),
        _row("CCTV-1", "运营商官方源"),
        _row("CCTV-1", CUSTOM_NAME, custom=True),
        _row("湖北卫视", CUSTOM_NAME, custom=True),
    ],
}


class TestCustomSourceToggle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        (root / "config").mkdir()
        (root / "output").mkdir()
        (root / "output" / "latest.json").write_text(
            json.dumps(RESULT, ensure_ascii=False), encoding="utf-8"
        )
        (root / "output" / "result.json").write_text(
            json.dumps(RESULT, ensure_ascii=False), encoding="utf-8"
        )
        os.environ.pop("HDIPTV_SECRET", None)
        self.addCleanup(os.environ.pop, "HDIPTV_SECRET", None)
        self.settings = load_settings(root)
        # 默认：自定义源启用
        custom.save(self.settings, [
            custom.CustomSource(name=CUSTOM_NAME, lines="CCTV-1,http://up.invalid/x.m3u8",
                                enabled=True),
        ])
        self.state = State(self.settings)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.state))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def _get(self, path: str) -> dict:
        with urllib.request.urlopen(self.base + path, timeout=5) as r:
            return json.loads(r.read().decode("utf-8"))

    def _get_text(self, path: str) -> str:
        with urllib.request.urlopen(self.base + path, timeout=5) as r:
            return r.read().decode("utf-8")

    def _set_custom(self, items: list[custom.CustomSource]) -> None:
        custom.save(self.state.settings, items)

    def _names(self) -> list[str]:
        return [r["name"] for r in self._get("/api/channels")["channels"]]

    def _stats(self) -> dict:
        return self._get("/api/status")["stats"]

    def test_enabled_custom_shown(self):
        self.assertEqual(sorted(self._names()), ["CCTV-1", "CCTV-1", "央视一套", "湖北卫视"])
        self.assertEqual(self._stats()["channels"], 4)
        self.assertEqual(self._stats()["streams"], 4)

    def test_disabled_custom_hidden_immediately(self):
        self._set_custom([
            custom.CustomSource(name=CUSTOM_NAME, lines="CCTV-1,http://up.invalid/x.m3u8",
                                enabled=False),
        ])
        # 不触发任何更新：我的频道、顶部统计、订阅立刻同步摘掉
        rows = self._get("/api/channels")["channels"]
        self.assertEqual([r["group"] for r in rows], ["央视频", "运营商官方源"])
        st = self._stats()
        self.assertEqual(st["channels"], 2)
        self.assertEqual(st["streams"], 2)
        m3u = self._get_text("/playlist.m3u")
        self.assertNotIn(CUSTOM_NAME, m3u)
        self.assertNotIn("湖北卫视", m3u)

    def test_deleted_custom_hidden_immediately(self):
        self._set_custom([])
        rows = self._get("/api/channels")["channels"]
        self.assertEqual([r["group"] for r in rows], ["央视频", "运营商官方源"])
        self.assertEqual(self._stats()["channels"], 2)
        m3u = self._get_text("/playlist.m3u")
        self.assertNotIn(CUSTOM_NAME, m3u)

    def test_reenabled_custom_shown_again(self):
        self._set_custom([])
        self.assertEqual(self._stats()["channels"], 2)
        self._set_custom([
            custom.CustomSource(name=CUSTOM_NAME, lines="CCTV-1,http://up.invalid/x.m3u8",
                                enabled=True),
        ])
        self.assertEqual(self._stats()["channels"], 4)
        self.assertIn(CUSTOM_NAME, self._get_text("/playlist.m3u"))

    def test_same_name_as_builtin_only_drops_custom_streams(self):
        """自定义源与内置模块同名时，只摘自定义那几条，内置线路照常保留。"""
        result = {
            "generated_at": "2026-12-18 17:15:00",
            "channels": [
                {
                    "name": "CCTV-1",
                    "group": "央视频",
                    "streams": [
                        {"url": "http://up.invalid/ysp.m3u8", "slug": "ysp", "grade": "1080P",
                         "height": 1080, "source": "综合频道", "custom": False},
                        {"url": "http://up.invalid/my.m3u8", "slug": "u:my", "grade": "1080P",
                         "height": 1080, "source": "央视频", "custom": True},
                    ],
                },
            ],
        }
        (self.state.settings.data_dir / "latest.json").write_text(
            json.dumps(result, ensure_ascii=False), encoding="utf-8"
        )
        self._set_custom([])
        rows = self._get("/api/channels")["channels"]
        self.assertEqual(len(rows), 1)
        self.assertEqual([s["source"] for s in rows[0]["streams"]], ["综合频道"])
        self.assertEqual(self._stats()["streams"], 1)

    def test_json_endpoint_filters_disabled_custom(self):
        self._set_custom([])
        d = self._get("/json")
        self.assertEqual([r["group"] for r in d["channels"]], ["央视频", "运营商官方源"])


if __name__ == "__main__":
    unittest.main()
