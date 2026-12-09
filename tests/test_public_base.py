"""对外地址推断。

反代进来的请求要拿到外网域名，内网直连要拿到内网地址——两者混了就会出现
「从外网打开面板，订阅地址却是 192.168.x.x」这种看着就没法用的问题。
"""

from __future__ import annotations

import time
import unittest

from iptvhd import service
from iptvhd.service import (
    _SEEN_PUBLIC, _container_ip, _lan_fallback, _looks_local, _loopback_url,
    _public_base,
)


class TestLooksLocal(unittest.TestCase):
    def test_lan_addresses(self):
        for host in (
            "192.168.10.2:9797", "127.0.0.1", "10.0.0.5", "172.16.3.2",
            "172.31.9.9", "localhost:9797", "nas.local", "box.lan", "[::1]:9797",
        ):
            self.assertTrue(_looks_local(host), host)

    def test_public_addresses(self):
        for host in ("iptv.example.com", "tv.example.com:8443", "8.8.8.8", "172.32.0.1"):
            self.assertFalse(_looks_local(host), host)


class TestPublicBase(unittest.TestCase):
    def setUp(self):
        _SEEN_PUBLIC["base"] = ""
        _SEEN_PUBLIC["at"] = 0.0

    def test_host_alone_is_used(self):
        self.assertEqual(
            _public_base({"Host": "192.168.10.2:9797"}),
            "http://192.168.10.2:9797",
        )

    def test_forwarded_host_wins_over_host(self):
        base = _public_base({
            "Host": "192.168.10.2:9797",
            "X-Forwarded-Host": "iptv.example.com:16666",
            "X-Forwarded-Proto": "https",
        })
        self.assertEqual(base, "https://iptv.example.com:16666")

    def test_rfc7239_forwarded_header(self):
        base = _public_base({
            "Host": "192.168.10.2:9797",
            "Forwarded": "for=1.2.3.4;host=tv.example.com;proto=https",
            "X-Forwarded-Proto": "https",
        })
        self.assertEqual(base, "https://tv.example.com")

    def test_manual_public_url_wins(self):
        base = _public_base(
            {"Host": "192.168.10.2:9797", "X-Forwarded-Host": "iptv.example.com"},
            "https://tv.example.com/",
        )
        self.assertEqual(base, "https://tv.example.com")

    def test_lan_direct_stays_lan(self):
        """内网直接访问时不能自作聪明换成外网域名——那要绕出去一圈。"""
        _public_base({"X-Forwarded-Host": "iptv.example.com", "X-Forwarded-Proto": "https"})
        self.assertEqual(
            _public_base({"Host": "192.168.10.2:9797"}),
            "http://192.168.10.2:9797",
        )

    def test_proxy_rewriting_host_falls_back_to_seen(self):
        """反代把 Host 改回内网、又不传 XFH 时，用之前见过的外网地址。"""
        _public_base({"X-Forwarded-Host": "iptv.example.com", "X-Forwarded-Proto": "https"})
        base = _public_base({"Host": "192.168.10.2:9797", "X-Forwarded-For": "1.2.3.4"})
        self.assertEqual(base, "https://iptv.example.com")

    def test_seen_expires(self):
        _SEEN_PUBLIC["base"] = "https://old.example.com"
        _SEEN_PUBLIC["at"] = 0.0
        self.assertEqual(
            _public_base({"Host": "192.168.10.2:9797", "X-Forwarded-For": "1.2.3.4"}),
            "http://192.168.10.2:9797",
        )


class TestLoopbackLogo(unittest.TestCase):
    """台标根地址不能是回环——客户端会把它当成「自己」。

    场景：用户在飞牛影视里用 ``http://127.0.0.1:9797/playlist.m3u`` 加订阅。
    播放地址走回环没问题（同一台机器），但台标是客户端加载的图，
    127.0.0.1 到了别的设备上就指向它自己，表现是「频道全有、图标全空」。
    """

    def setUp(self):
        self._old = service._lan_ip
        service._lan_ip = lambda: "192.168.1.50"
        self._old_lan = service._SEEN_LAN["base"]
        service._SEEN_LAN["base"] = ""
        service._SEEN_LAN["at"] = 0.0

    def tearDown(self):
        service._lan_ip = self._old
        service._SEEN_LAN["base"] = self._old_lan
        service._SEEN_LAN["at"] = 0.0

    def test_loopback_detection(self):
        for url in (
            "http://127.0.0.1:9797/logo", "http://localhost:9797/logo",
            "http://[::1]:9797/logo", "http://0.0.0.0:9797/logo",
        ):
            self.assertTrue(_loopback_url(url), url)
        for url in (
            "http://192.168.1.50:9797/logo", "https://iptv.example.com/logo",
            "http://8.8.8.8/logo", "", "not a url",
        ):
            self.assertFalse(_loopback_url(url), url)

    def test_loopback_swapped_keeps_port_and_path(self):
        self.assertEqual(
            _lan_fallback("http://127.0.0.1:9797/logo"),
            "http://192.168.1.50:9797/logo",
        )
        self.assertEqual(
            _lan_fallback("http://localhost:9797/logo"),
            "http://192.168.1.50:9797/logo",
        )
        self.assertEqual(
            _lan_fallback("http://[::1]:9797/logo"),
            "http://192.168.1.50:9797/logo",
        )

    def test_secret_prefix_survives(self):
        self.assertEqual(
            _lan_fallback("http://127.0.0.1:9797/abc/logo"),
            "http://192.168.1.50:9797/abc/logo",
        )

    def test_lan_and_public_left_alone(self):
        for url in (
            "http://192.168.1.50:9797/logo",
            "https://iptv.example.com/logo",
            "http://8.8.8.8/logo",
        ):
            self.assertEqual(_lan_fallback(url), url)

    def test_no_lan_ip_keeps_original(self):
        """拿不到局域网 IP 时别乱改，原样返回总比给个坏地址强。"""
        service._lan_ip = lambda: ""
        self.assertEqual(
            _lan_fallback("http://127.0.0.1:9797/logo"),
            "http://127.0.0.1:9797/logo",
        )


class TestSeenLanFallback(unittest.TestCase):
    """默认 bridge 网络下容器探测到的是 172.17.x，客户端到不了。

    这时只能靠「客户端自己用过哪个地址」：浏览器用 192.168.1.5:9797 打开过
    面板，就把它记下来，订阅里写 127.0.0.1 时拿它顶上去。
    """

    def setUp(self):
        self._old = service._lan_ip
        service._lan_ip = lambda: ""
        self._old_lan = service._SEEN_LAN["base"]
        service._SEEN_LAN["base"] = "http://192.168.1.5:9797"
        service._SEEN_LAN["at"] = time.time()

    def tearDown(self):
        service._lan_ip = self._old
        service._SEEN_LAN["base"] = self._old_lan
        service._SEEN_LAN["at"] = 0.0

    def test_uses_seen_lan_when_probe_fails(self):
        self.assertEqual(
            _lan_fallback("http://127.0.0.1:9797/logo"),
            "http://192.168.1.5:9797/logo",
        )

    def test_seen_port_must_match(self):
        """反代（https:16666）和本机（http:9797）不能互相串。"""
        self.assertEqual(
            _lan_fallback("http://127.0.0.1:8899/logo"),
            "http://127.0.0.1:8899/logo",
        )

    def test_container_ip_never_used(self):
        for ip in ("172.17.0.2", "172.18.0.5", "172.31.9.9"):
            self.assertTrue(_container_ip(ip), ip)
        for ip in ("192.168.1.5", "10.0.0.9", "172.32.1.1", "8.8.8.8"):
            self.assertFalse(_container_ip(ip), ip)

    def test_seen_container_address_rejected(self):
        """万一记录到的是容器地址（比如反代恰好是 172.x），也不能用。"""
        service._SEEN_LAN["base"] = "http://172.18.0.5:9797"
        self.assertEqual(
            _lan_fallback("http://127.0.0.1:9797/logo"),
            "http://127.0.0.1:9797/logo",
        )


class TestLogoRoot(unittest.TestCase):
    """台标基地址可以与对外地址分开配。

    场景：飞牛影视由它自己的服务端拉台标，且不接私网地址——用局域网 IP 加
    订阅时图标全是灰块，换成公网 https 域名就正常。但播放不能跟着走公网，
    所以台标单独配一个基址，播放仍用局域网地址。
    """

    def test_default_follows_base(self):
        self.assertEqual(
            service._logo_root("", "abc", "http://192.168.10.2:9797/abc"),
            "http://192.168.10.2:9797/abc/logo",
        )

    def test_default_without_secret(self):
        self.assertEqual(
            service._logo_root("", "", "http://192.168.10.2:9797"),
            "http://192.168.10.2:9797/logo",
        )

    def test_configured_root_gets_secret_and_suffix(self):
        self.assertEqual(
            service._logo_root("https://tv.example.com", "abc", "http://192.168.10.2:9797/abc"),
            "https://tv.example.com/abc/logo",
        )

    def test_configured_trailing_slash(self):
        self.assertEqual(
            service._logo_root("https://tv.example.com/", "abc", ""),
            "https://tv.example.com/abc/logo",
        )

    def test_configured_already_has_secret(self):
        """用户自己把密码段写进去了，不能接两次。"""
        self.assertEqual(
            service._logo_root("https://tv.example.com/abc", "abc", ""),
            "https://tv.example.com/abc/logo",
        )

    def test_configured_full_logo_path(self):
        """直接贴了整条 .../logo 也认，不能拼成 /logo/logo。"""
        self.assertEqual(
            service._logo_root("https://tv.example.com/abc/logo", "abc", ""),
            "https://tv.example.com/abc/logo",
        )
        self.assertEqual(
            service._logo_root("https://tv.example.com/logo", "abc", ""),
            "https://tv.example.com/abc/logo",
        )

    def test_configured_without_secret(self):
        self.assertEqual(
            service._logo_root("https://tv.example.com", "", "http://192.168.10.2:9797"),
            "https://tv.example.com/logo",
        )

    def test_nothing_at_all(self):
        """离线生成静态 m3u：返回空串，调用方退回来源自带地址。"""
        self.assertEqual(service._logo_root("", "", ""), "")

    def test_loopback_swap_still_applies(self):
        """没配台标基址、又用 127.0.0.1 订阅时，回环照旧换局域网 IP。"""
        old = service._lan_ip
        service._lan_ip = lambda: "192.168.1.50"
        try:
            root = service._logo_root("", "abc", "http://127.0.0.1:9797/abc")
            self.assertEqual(_lan_fallback(root), "http://192.168.1.50:9797/abc/logo")
        finally:
            service._lan_ip = old


class TestLogoBaseSetting(unittest.TestCase):
    """面板提交的「台标地址」要能存下来、读出来。"""

    def test_coerce_strips_trailing_slash(self):
        from iptvhd.settings import coerce_panel

        self.assertEqual(
            coerce_panel({"logo_base": " https://tv.example.com/ "})["logo_base"],
            "https://tv.example.com",
        )
        self.assertEqual(coerce_panel({"logo_base": ""})["logo_base"], "")

    def test_panel_overrides_config(self):
        from iptvhd.settings import Settings

        s = Settings(root=__import__("pathlib").Path("."))
        s.panel["logo_base"] = "https://panel.example.com"
        self.assertEqual(s.logo_base, "https://panel.example.com")
        s.panel["logo_base"] = ""
        self.assertEqual(s.logo_base, "")


if __name__ == "__main__":
    unittest.main()
