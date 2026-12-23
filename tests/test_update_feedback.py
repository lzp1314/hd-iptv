"""「更新此源」的界面反馈：后端暴露任务模块/已用时间，前端显示进度与完成结果。

以前点「更新此源」只回一句「已开始」，卡片状态不变、没有进度，用户会以为没反应。
这里锁住：状态接口带 update_module/update_elapsed/last_duration；忙碌时再点得到
正在更新的模块名；前端有轮询进度、卡片「更新中…」和完成结果的提示。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from iptvhd.service import State, make_handler
from iptvhd.settings import load_settings

WEB = Path(__file__).resolve().parent.parent / "web"


class _FakeReport:
    def as_dict(self) -> dict:
        return {"channels_matched": 3}


class TestUpdateFeedback(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "config").mkdir()
        (root / "output").mkdir()
        os.environ.pop("HDIPTV_SECRET", None)
        self.addCleanup(os.environ.pop, "HDIPTV_SECRET", None)
        self.settings = load_settings(root)
        self.state = State(self.settings)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.state))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def _get(self, path: str) -> dict:
        with urllib.request.urlopen(self.base + path, timeout=5) as r:
            return json.loads(r.read().decode("utf-8"))

    def _post(self, path: str, payload: dict) -> dict:
        req = urllib.request.Request(
            self.base + path,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read().decode("utf-8"))

    def test_status_exposes_update_module_and_elapsed(self):
        self.state.running = True
        self.state.update_module = "运营商官方源"
        self.state._run_started = time.monotonic() - 5.0
        d = self._get("/api/status")
        self.assertEqual(d["update_module"], "运营商官方源")
        self.assertIsNotNone(d["update_elapsed"])
        self.assertGreaterEqual(d["update_elapsed"], 4.5)
        self.assertIn("last_duration", d)

    def test_busy_update_names_running_module(self):
        self.state.running = True
        self.state.update_module = "央视频"
        d = self._post("/api/update", {"module": "咪咕视频"})
        self.assertFalse(d["started"])
        self.assertEqual(d["active_module"], "央视频")
        self.assertIn("央视频", d["message"])

    def test_trigger_records_module_and_duration(self):
        def fake_update(settings, log=None, *, only_module="", skip_modules=(), measure=False):
            self.assertEqual(only_module, "央视频")
            time.sleep(0.05)
            return _FakeReport()

        with patch("iptvhd.service.run_update", fake_update), \
                patch.object(State, "_warm_assets", lambda self: None):
            self.assertTrue(self.state.trigger("央视频"))
            self.assertEqual(self.state.update_module, "央视频")
            # 运行中再触发会被拒绝，且不覆盖正在更新的模块
            self.assertFalse(self.state.trigger("咪咕视频"))
            self.assertEqual(self.state.update_module, "央视频")
            deadline = time.monotonic() + 3
            while self.state.running and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse(self.state.running)
            self.assertEqual(self.state.update_module, "央视频")
            self.assertIsNotNone(self.state.last_duration)

    def test_frontend_shows_busy_progress_and_result(self):
        js = (WEB / "app.js").read_text(encoding="utf-8")
        css = (WEB / "style.css").read_text(encoding="utf-8")
        for marker in (
            "setModuleUpdateNote",
            "pollModuleWatch",
            "update_module",
            "update_elapsed",
            "正在只更新",
            "更新中…",
            "更新完成",
            'saveSettings("btnModuleSave", "moduleNote", false)',
        ):
            self.assertIn(marker, js)
        self.assertIn("builtin-module.is-updating", css)
        self.assertIn("hint.result.busy", css)


if __name__ == "__main__":
    unittest.main()
