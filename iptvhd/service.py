"""内置 HTTP 服务：结果分发 + 网页面板 + 定时更新。"""

from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from . import __version__, writers
from .epg import Epg
from .logos import Logos
from .models import Channel, Stream
from .pipeline import load_result, load_sources, run_update
from .relay import (
    Relay, RelayError, ScanGuard, channel_name, channel_slug, is_vlc_ua,
    pad_body, padded_playlist, static_ua,
)
from .region import detect
from .remote_logo import RemoteLogos
from .settings import (
    Settings, clean_secret, coerce_panel, display_module, module_token, token_module, write_panel,
)

WEB_DIR = Path(__file__).resolve().parent.parent / "web"

M3U_TYPE = "audio/x-mpegurl; charset=utf-8"

# 反代把 Host 改回内网地址时，服务端就再也没法从请求里看出外网域名了。
# 所以只要见过一次外网地址（面板、订阅、播放都算），就记下来，
# 之后经反代进来的请求生成播放地址时用它，免得订阅列表里全是 192.168.x.x。
_SEEN_PUBLIC: dict[str, object] = {"base": "", "at": 0.0}
_SEEN_TTL = 7 * 86400.0

_LOOPBACK_NAMES = ("localhost", "0.0.0.0", "::1")

# 本机局域网 IP 缓存。取不到时也缓存一小会儿，免得每个请求都卡在超时上。
_LAN_IP: dict[str, object] = {"ip": "", "at": 0.0}
_LAN_IP_TTL_OK = 300.0
_LAN_IP_TTL_FAIL = 60.0

# 客户端真用过的非回环地址（浏览器打开面板、播放器拉订阅都算）。
# 容器里探测到的地址常常是 docker 内网，客户端到不了；这时只能靠这条线索。
_SEEN_LAN: dict[str, object] = {"base": "", "at": 0.0}
_SEEN_LAN_TTL = 7 * 86400.0


def _loopback_url(url: str) -> bool:
    """这个地址是不是只有本机能用（127.x / localhost / ::1）。"""
    try:
        host = (urlsplit(url).hostname or "").strip().lower()
    except ValueError:
        return False
    if not host:
        return False
    return host in _LOOPBACK_NAMES or host.startswith("127.")


def _container_ip(ip: str) -> bool:
    """像不像 docker 内网地址（172.16/12）。

    默认 bridge 网络下，容器里探测到的「本机地址」是 ``172.17.0.x`` 这种，
    换个设备根本连不上。dockerd 默认就用 172.17/16，compose 自建网络也落在
    172.18~172.31，所以这一段整体不当局域网地址用。
    """
    if not ip.startswith("172."):
        return False
    try:
        return 16 <= int(ip.split(".")[1]) <= 31
    except (IndexError, ValueError):
        return False


def _lan_ip() -> str:
    """本机在局域网里的 IP；取不到就返回空串。

    手法是往外部地址建一个 UDP ``connect``——内核只做路由选路，不发包，
    也不查 DNS，所以断网时同样秒回。拿到的是默认出口那块网卡的地址：
    host 网络下正好是 NAS 的局域网 IP，bridge 网络下则是容器地址，
    后者对客户端没用，直接丢掉。
    """
    now = time.time()
    cached = str(_LAN_IP.get("ip") or "")
    if cached and now - float(_LAN_IP.get("at") or 0.0) <= _LAN_IP_TTL_OK:
        return cached
    if not cached and now - float(_LAN_IP.get("at") or 0.0) <= _LAN_IP_TTL_FAIL:
        return ""

    ip = ""
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(0.2)
        sock.connect(("223.5.5.5", 80))
        ip = str(sock.getsockname()[0] or "")
    except OSError:
        ip = ""
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
    if not ip or ip.startswith("127.") or _container_ip(ip):
        # 兜底：从主机名解析。容器里通常拿到的还是容器地址，所以只当备胎。
        ip = ""
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                cand = str(info[4][0] or "")
                if cand and not cand.startswith("127.") and not _container_ip(cand):
                    ip = cand
                    break
        except OSError:
            ip = ""

    _LAN_IP["ip"] = ip
    _LAN_IP["at"] = now
    return ip


def _seen_lan(want_port: int | None) -> str:
    """客户端以前真用过的局域网地址（端口一致才算数）。

    只认私网 IP：``192.168.*`` / ``10.*``。端口必须和当前订阅地址一致，
    否则套反代（https:16666）和内网（http:9797）会互相串。docker 网段
    （172.16/12）同样排除——那是容器地址，客户端到不了。
    """
    base = str(_SEEN_LAN.get("base") or "")
    if not base or time.time() - float(_SEEN_LAN.get("at") or 0.0) > _SEEN_LAN_TTL:
        return ""
    try:
        parts = urlsplit(base)
        port = parts.port
    except ValueError:
        return ""
    if port != want_port:
        return ""
    host = (parts.hostname or "").strip().lower()
    if not host or host.startswith("127.") or host in _LOOPBACK_NAMES:
        return ""
    if _container_ip(host):
        return ""
    if not (host.startswith("192.168.") or host.startswith("10.")):
        return ""
    return host


def _swap_host(url: str, ip: str) -> str:
    """把地址的主机换成 ``ip``，协议、端口、路径一起保留。"""
    parts = urlsplit(url)
    netloc = f"{ip}:{parts.port}" if parts.port else ip
    return parts._replace(netloc=netloc).geturl()


def _lan_fallback(url: str) -> str:
    """回环地址换成本机局域网 IP；换不了（或本来就不是回环）就原样返回。

    订阅是「服务端发给客户端」的清单，里面写 ``127.0.0.1`` 只对服务端自己
    有效。用本机地址加订阅时（飞牛影视就在 NAS 上这么加），播放地址走回环
    没问题，但**台标是客户端浏览器/播放器去加载的**，它会把 127.0.0.1 理解
    成「它自己」，于是台标全空。所以台标根地址必须换成局域网 IP。
    """
    if not url or not _loopback_url(url):
        return url
    parts = urlsplit(url)
    ip = _lan_ip() or _seen_lan(parts.port)
    if not ip:
        return url
    try:
        return _swap_host(url, ip)
    except ValueError:
        return url




def _looks_local(host: str) -> bool:
    """判断 Host 是不是只能在局域网里用的地址。"""
    name = host.strip().lower()
    if not name or name.startswith("["):        # IPv6 字面量一律当本地
        return True
    name = name.rsplit(":", 1)[0] if ":" in name else name
    if name in ("localhost", "0.0.0.0"):
        return True
    if name.startswith(("127.", "10.", "192.168.", "169.254.")):
        return True
    if name.startswith("172."):
        try:
            return 16 <= int(name.split(".")[1]) <= 31
        except (IndexError, ValueError):
            return False
    return name.endswith((".local", ".lan", ".home"))


def _seen_public() -> str:
    base = str(_SEEN_PUBLIC.get("base") or "")
    at = float(_SEEN_PUBLIC.get("at") or 0.0)
    if base and time.time() - at <= _SEEN_TTL:
        return base
    return ""


def _public_base(headers, public_url: str = "") -> str:
    """算出这次请求该用哪个对外地址。

    配了 ``PUBLIC_URL`` 就用它；否则按请求头推。套了反向代理时，
    ``X-Forwarded-Host`` / ``Forwarded`` 会带出真实的外网域名和端口。

    有些反代图省事，把 ``Host`` 改回内网地址又不传 forwarded 头，这时候服务端
    看到的就是 ``192.168.x.x``。遇到这种情况退回「以前见过的那个外网地址」——
    总比给外网播放器一个内网 IP 强。内网直连（没有 forwarded 头）不这样处理，
    否则内网看个电视还要绕到外网域名去。
    """
    if public_url:
        return public_url.rstrip("/")

    host = (headers.get("X-Forwarded-Host") or "").split(",")[0].strip()
    if not host:
        # RFC 7239：Forwarded: for=1.2.3.4;host=tv.example.com;proto=https
        for part in (headers.get("Forwarded") or "").split(";"):
            key, _, value = part.partition("=")
            if key.strip().lower() == "host":
                host = value.strip().strip('"')
                break
    if not host:
        host = (headers.get("X-Original-Host") or "").split(",")[0].strip()
    if not host:
        host = (headers.get("Host") or "").strip()
    if not host:
        return _seen_public()

    proto = (headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    if proto not in ("http", "https"):
        proto = "https" if headers.get("X-Forwarded-Ssl") == "on" else "http"
    here = f"{proto}://{host}"

    # 记一笔客户端实际用过、而且它自己肯定能访问到的地址。容器里探测不到
    # NAS 的局域网 IP，这条记录是「订阅用 127.0.0.1 加、台标要换成什么」的
    # 唯一可靠线索。
    if not _loopback_url(here):
        _SEEN_LAN["base"] = here
        _SEEN_LAN["at"] = time.time()

    if not _looks_local(host):
        _SEEN_PUBLIC["base"] = here
        _SEEN_PUBLIC["at"] = time.time()
        return here

    via_proxy = any(headers.get(h) for h in ("X-Forwarded-For", "X-Real-IP", "X-Forwarded-Host"))
    if via_proxy:
        return _seen_public() or here
    return here

def secret_prefix(secret: str) -> str:
    """密码段的 URL 形式：``/abc``；没设密码就是空串。"""
    return f"/{quote(secret, safe='')}" if secret else ""


def with_secret(base: str, secret: str) -> str:
    """把密码段接到对外地址后面。

    订阅、台标、节目单、转发地址全都从这一个 base 派生，所以只要这里带上密码，
    整条链路（清单 → 分片 → 台标）就都带着，不用逐处改。
    用户如果自己把密码写进 ``PUBLIC_URL`` 了，就别重复接一次。
    """
    if not base or not secret:
        return base
    base = base.rstrip("/")
    for tail in (secret_prefix(secret), "/" + secret):
        if base.endswith(tail):
            return base
    return base + secret_prefix(secret)


def _logo_root(configured: str, secret: str, base: str) -> str:
    """订阅里台标图应该指向哪里。

    三种情况，优先级从高到低：

    1. 面板/配置里填了「台标地址」→ 用它。用户填服务根地址
       （``https://tv.example.com``）或者整条 ``.../logo`` 都认，
       密码段在这里统一补齐，绝不重复加。
    2. 没填 → 跟对外地址走 ``{base}/logo``，局域网订阅就是局域网地址。
    3. 连 base 都没有（离线生成静态 m3u）→ 空串，调用方退回来源自带地址。

    为什么要能单独指定：飞牛影视这类客户端由**它自己的服务端**去拉台标，
    并且不接私网地址（SSRF 防护）。所以 ``http://192.168.x.x:9797/logo/...``
    一张都不取，列表全是灰块；换成公网 https 域名立刻正常。但播放不能跟着
    走公网（1080P 持续流量，绕反代成本高），于是台标和播放分开配置。
    """
    configured = (configured or "").strip().rstrip("/")
    if configured:
        root = configured[: -len("/logo")] if configured.endswith("/logo") else configured
        return with_secret(root, secret) + "/logo"
    base = (base or "").rstrip("/")
    return f"{base}/logo" if base else ""


def _channels_from_result(result: dict) -> list[Channel]:
    """把 result.json 还原成 Channel/Stream，供按请求现拼 m3u。

    地址、画质这些落过盘的信息都在，唯独没有 logo 和 UA——这两个由
    服务端自己补（台标走 /logo，UA 走中转），不需要从文件里读。
    """
    channels: list[Channel] = []
    for row in result.get("channels", []) or []:
        streams = []
        for item in row.get("streams", []) or []:
            url = str(item.get("url") or "")
            slug = str(item.get("slug") or "")
            # 采集阶段可以只登记 slug、不取地址（地址在播放时现换）
            if not url and not slug:
                continue
            streams.append(
                Stream(
                    url=url,
                    slug=slug,
                    height=int(item.get("height") or 0),
                    width=int(item.get("width") or 0),
                    # 编码要带上：面板据此避开 H.265（浏览器解不了）
                    codec=str(item.get("codec") or ""),
                    # 自定义源：直连标记决定 _play_url 用原地址还是 /live/<slug>
                    custom=bool(item.get("custom")),
                    direct=bool(item.get("direct")),
                    # 源名用于判断这条自定义流所属的自定义源是否仍启用
                    source=str(item.get("source") or ""),
                )
            )
        name = str(row.get("name") or "")
        if name and streams:
            channels.append(Channel(name=name, group=str(row.get("group") or "未分组"), streams=streams))
    return channels


def _visible(channels: list[Channel], hidden: list[str]) -> list[Channel]:
    """去掉面板里隐藏掉的台。

    只过滤对外输出，result.json 里的原始条目一个不删——所以「恢复」是即时的，
    不用等下一轮更新把台重新采集回来。
    """
    if not hidden:
        return channels
    blocked = set(hidden)
    return [c for c in channels if c.name not in blocked]


def warm_neighbors(channels: list[Channel]) -> dict[str, str]:
    """订阅顺序里「下一个央视频台」，供换台预热用。

    只认**紧挨着的下一个**：中间隔了别的模块说明已经跨分组，遥控器换台不会一步
    跨过去，预热那个台纯属浪费出口配额。只收央视频的台——别的源换台没有
    「换票 + 取清单」这两跳，预热没有收益。
    """
    from . import ysp

    keys: list[str] = []
    for channel in channels:
        key = ""
        for stream in channel.streams:
            slug = (stream.slug or "").lower()
            if slug in ysp.CHANNEL_BY_SLUG:
                key = slug
                break
        keys.append(key)
    out: dict[str, str] = {}
    for index, key in enumerate(keys[:-1]):
        nxt = keys[index + 1]
        if key and nxt and nxt != key:
            out[key] = nxt
    return out


def _module_channels(result: dict | None) -> dict[str, dict]:
    """从最近一次结果里按展示模块汇总「抓到了哪些频道」。

    只做本地汇总、不发网络。返回 ``{模块名: {"total": N, "groups": {分类: [频道名]}}}``，
    分类用央视 / 卫视 / 其它三档，供面板模块卡片顶部显示。result 可能是旧文件或缺
    字段，一律按空处理，绝不让面板因为一份坏结果打不开。
    """
    if not result:
        return {}
    channels = result.get("channels")
    if not isinstance(channels, list):
        return {}
    out: dict[str, dict] = {}
    for ch in channels:
        if not isinstance(ch, dict):
            continue
        module = display_module(str(ch.get("group") or "").strip()) or "未分组"
        name = str(ch.get("name") or "").strip()
        if not name:
            continue
        bucket = out.setdefault(module, {"total": 0, "groups": {}})
        bucket["total"] += 1
        upper = name.upper()
        if "央视" in name or "CCTV" in upper or "CGTN" in upper or "CETV" in upper:
            cat = "央视"
        elif "卫视" in name:
            cat = "卫视"
        else:
            cat = "其它"
        bucket["groups"].setdefault(cat, []).append(name)
    for bucket in out.values():
        for names in bucket["groups"].values():
            names.sort()
    return out


def _region_scope(settings: Settings, module: str) -> tuple[bool, str]:
    """内置运营商/本省模块在当前宽带上是否可用；不可用时给出原因（面板直接显示）。"""
    from . import autoregion
    from . import region as region_mod

    if module == "湖北移动源":
        province, isp = autoregion.region_of(settings)
        if province and isp and (province, isp) != ("hubei", "mobile"):
            where = " · ".join(
                x for x in (region_mod.PROVINCES.get(province, province),
                            region_mod.ISP_NAMES.get(isp, isp)) if x
            )
            return False, f"仅湖北移动宽带可用；当前设置为 {where}，已自动跳过"
        return True, ""
    if module == "本省官方源":
        st = autoregion.status(settings)
        skip = str(st.get("skip_reason") or "")
        return (False, skip) if skip else (True, "")
    return True, ""


def _module_catalog(settings: Settings, result: dict | None = None) -> dict:
    """面板「数据源」页的模块清单：内置大类 + 更多源。

    内置大类（咪咕视频 / 央视频 / 第三方聚合源 / 湖北移动源）置顶，点开可展开
    各自的配置；sources.toml 里其余源收进「更多源」折叠区，仍各自一个开关。
    复用 load_sources：它已经把 sources.toml、注入的咪咕、本省自动源汇到一起，
    并把面板关掉的标成 enabled=False。这里只读本地配置，不发网络。
    ``result`` 传入时，每个模块额外带上最近一次抓到的频道（分类 + 频道名）。
    """
    from .kids import KIDS_MODULE
    from .settings import BUILTIN_MODULES, default_module_order, display_module, order_modules

    try:
        sources = load_sources(settings)
    except Exception:  # noqa: BLE001 - 面板不该因为一份写坏的 sources.toml 打不开
        sources = []

    by_name = {
        str(x.get("name") or "").strip(): x
        for x in sources
        if str(x.get("name") or "").strip()
    }
    found = _module_channels(result)
    # 采集统计：底层源名 → 抓取条数。模块关掉时 result 里可能没有它的频道，
    # 这时用采集条数兜底，卡片上仍能显示「上次抓到 N 条」。
    stats = {
        str(row.get("name") or "").strip(): row
        for row in (((result or {}).get("report", {}) or {}).get("sources", []) or [])
        if str(row.get("name") or "").strip()
    }
    # 分模块台账（v0.11.29 起）：采集→去重→探测→过滤→频道，卡片上直接展示
    ledgers = {
        str(row.get("name") or "").strip(): row
        for row in (((result or {}).get("report", {}) or {}).get("modules", []) or [])
        if isinstance(row, dict) and str(row.get("name") or "").strip()
    }
    # 模块顺序：默认顺序打底，面板拖拽保存过就按保存的顺序排（少儿频道也在内，
    # 但它的卡片数据单独放在 catalog["kids"]，这里只跳过它）。
    module_order = order_modules(default_module_order(), settings.module_order)
    builtins: list[dict] = []
    for module in module_order:
        if module not in BUILTIN_MODULES:
            continue
        members = BUILTIN_MODULES[module]
        # 模块只要有任意一个底层源在、且没被面板关，就算开着
        present = [m for m in members if m in by_name]
        available, skip_reason = _region_scope(settings, module)
        if module == "本省官方源":
            # 本省官方源是按需拉取：缓存还没落盘时 sources 里没有它，但模块
            # 本身仍是「开着」的，面板要显示它正在等拉取，而不是显示已关闭。
            # 湖北移动已内置运营商源，本省这台默认关闭（可手动打开）。
            from . import autoregion

            enabled = bool(
                settings.auto_region
                and available
                and not settings.module_disabled(module)
                and not autoregion.default_off(settings)
            )
        else:
            enabled = any(bool(by_name[m].get("enabled", True)) for m in present)
            if not available:
                enabled = False
        ch = found.get(module, {"total": 0, "groups": {}})
        collected = sum(int(stats.get(m, {}).get("count") or 0) for m in members)
        entry = {
            "name": module,
            "key": module_token(module),
            "in_main": settings.main_included(module),
            "members": list(members),
            "types": sorted({str(by_name[m].get("type") or "") for m in present if by_name[m].get("type")}),
            "enabled": enabled,
            "available": available,
            "skip_reason": skip_reason,
            "configurable": module in {"咪咕视频", "央视频"},
            "channels": ch["groups"],
            "count": ch["total"],
            "collected": collected,
            "ledger": ledgers.get(module),
        }
        if module == "本省官方源":
            from . import autoregion
            entry["local"] = autoregion.status(settings)
        builtins.append(entry)

    # 少儿频道有专属卡片和独立开关，不在 BUILTIN_MODULES 里；这里也把它的
    # 频道清单带出去，卡片和配置弹窗才能像其它模块一样列出「抓到了哪些台」。
    kids_found = found.get(KIDS_MODULE, {"total": 0, "groups": {}})
    kids_stats = stats.get(KIDS_MODULE) or {}
    kids = {
        "name": KIDS_MODULE,
        "key": module_token(KIDS_MODULE),
        "in_main": settings.main_included(KIDS_MODULE),
        "channels": kids_found["groups"],
        "count": kids_found["total"],
        "collected": int(kids_stats.get("count") or 0) or kids_found["total"],
        "ledger": ledgers.get(KIDS_MODULE),
    }

    # 少儿是独立采集模块，但它有专属卡片和独立开关，不能再混进「更多源」
    covered = {m for members in BUILTIN_MODULES.values() for m in members} | {KIDS_MODULE}
    others: list[dict] = []
    for name, item in by_name.items():
        if name in covered:
            continue
        # 自定义源有专属卡片（面板里在少儿频道后面），不再列进「更多源」，
        # 否则同一个源在两处各有一个开关，面板上关一个、另一处还显示开着。
        if str(item.get("type") or "") == "custom":
            continue
        others.append({
            "name": name,
            "key": module_token(name),
            "in_main": settings.main_included(name),
            "type": str(item.get("type") or ""),
            "enabled": bool(item.get("enabled", True)),
            "ledger": ledgers.get(display_module(name)),
        })
    # 自定义源不进「更多源」，但它那张卡片同样是网格里的一个模块。状态行的
    # 「共 N 个模块」要把它算上，否则用户加一条自定义源，这个总数反而不动。
    try:
        from .custom import load as _load_custom

        custom_items = _load_custom(settings)
    except Exception:  # noqa: BLE001 - 坏了就当没有，不能连累整页
        custom_items = []
    custom = {
        "count": len(custom_items),
        "enabled": sum(1 for x in custom_items if x.enabled),
        # 自定义源也参与「进主订阅」勾选和自选订阅：面板要拿到每个源的名字与键
        "items": [
            {
                "name": x.name,
                "key": module_token(x.name),
                "in_main": settings.main_included(x.name),
                "enabled": bool(x.enabled),
            }
            for x in custom_items
        ],
        # 自定义源的台账也带上，卡片上能和内置模块一样显示上次运行结果
        "ledgers": {
            x.name: ledgers.get(x.name)
            for x in custom_items
            if x.name in ledgers
        },
    }
    return {"builtins": builtins, "others": others, "kids": kids, "custom": custom, "order": module_order}


# 日志行里的模块标记：[采集·第三方聚合源] / [探测·央视频] / [汇总·…]
_MODULE_LOG_MARK = re.compile(r"^\[\d{1,2}:\d{2}:\d{2}\]\s*\[(?:采集|探测|汇总)·([^\]]+)\]")
_MODULE_LOG_BRACKET = re.compile(r"^\[\d{1,2}:\d{2}:\d{2}\]\s*\[([^\]]+)\]")
# 旧日志里用的短标签 → 模块名（日志分区时归到对应模块下）
_MODULE_LOG_ALIAS = {"咪咕": "咪咕视频"}


def _module_log_names(settings: Settings, result: dict | None = None) -> list[str]:
    """日志分区用到的模块名：内置顺序 → 少儿 → 其它源 → 自定义源。"""
    from .kids import KIDS_MODULE
    from .settings import BUILTIN_MODULES

    names: list[str] = list(BUILTIN_MODULES) + [KIDS_MODULE]
    try:
        for item in load_sources(settings):
            m = display_module(str(item.get("name") or "").strip())
            if m and m not in names:
                names.append(m)
    except Exception:  # noqa: BLE001 - 源配置坏了不影响日志页打开
        pass
    for row in (((result or {}).get("report", {}) or {}).get("modules", []) or []):
        m = str(row.get("name") or "") if isinstance(row, dict) else ""
        if m and m not in names:
            names.append(m)
    return names


def _module_tag_of(line: str, names: set[str]) -> str:
    """这一行日志属于哪个模块；公共步骤（去重/归一化/网络/设置…）返回空串。"""
    m = _MODULE_LOG_MARK.match(line)
    if m:
        return m.group(1).strip()
    b = _MODULE_LOG_BRACKET.match(line)
    if b:
        tag = b.group(1).strip()
        tag = _MODULE_LOG_ALIAS.get(tag, tag)
        if tag in names:
            return tag
    return ""


def _log_sections(logs: list[str], names: list[str], *, per_module: int = 80) -> dict:
    """运行日志按模块分区：每个模块各自保留最近 ``per_module`` 条，互不挤压。"""
    known = set(names)
    mods: dict[str, list[str]] = {n: [] for n in names}
    global_lines: list[str] = []
    for line in logs:
        tag = _module_tag_of(line, known)
        if tag:
            mods.setdefault(tag, []).append(line)
        else:
            global_lines.append(line)
    return {
        "all": logs[-300:],
        "global": global_lines[-per_module:],
        "modules": {n: rows[-per_module:] for n, rows in mods.items()},
    }


def _module_disabled_names(settings: Settings) -> set[str]:
    """把关闭的模块开关归一成展示模块名，供订阅和「我的频道」共用一套判断。

    旧配置里关的可能是底层源名或展示名，统一经 display_module 归一，升级后
    原先关掉的模块仍然关着。两个出口都读这里，避免规则漂移——以前订阅过滤
    了、「我的频道」没过滤，才会出现"关掉的源还在列表里"的不一致。
    """
    from .kids import KIDS_MODULE

    names = {display_module(x) for x in settings.disabled_modules}
    # 少儿有自己的 kids_enabled 开关，不在 disabled_modules 里；没开也按
    # 「模块关掉」处理，主订阅和「我的频道」才不会出现一个空壳少儿分组。
    if not settings.kids_enabled:
        names.add(KIDS_MODULE)
    return names


def _enabled_custom_names(settings: Settings) -> set[str] | None:
    """当前启用的自定义源名集合；读取失败返回 None（宁可不滤，也不误伤）。

    停用/删除自定义源只改 ``custom_sources.json``，上一轮结果里还留着它的台。
    输出层拿这份集合把停用/已删除的自定义源线路摘掉，才能立刻生效。
    """
    try:
        from . import custom as custom_store

        items = custom_store.load(settings)
    except Exception:  # noqa: BLE001 - 坏文件不能让整个面板打不开
        return None
    return {x.name for x in items if x.enabled}


def _custom_visible(channels: list[Channel], settings: Settings) -> list[Channel]:
    """自定义源停用/删除立即生效：摘掉上一轮结果里残留的该源线路。

    按每条流的 ``custom`` 标记 + ``source`` 判断，只动自定义源，内置模块不受影响；
    若自定义源与内置模块同名混在同一分组里，也只摘自定义那几条。
    """
    enabled = _enabled_custom_names(settings)
    if enabled is None:
        return channels
    out: list[Channel] = []
    for ch in channels:
        if not any(s.custom for s in ch.streams):
            out.append(ch)
            continue
        kept = [s for s in ch.streams if not s.custom or s.source in enabled]
        if not kept:
            continue
        if len(kept) == len(ch.streams):
            out.append(ch)
        else:
            out.append(Channel(name=ch.name, group=ch.group, streams=kept))
    return out


def _row_custom_visible(row: dict, enabled: set[str] | None) -> dict | None:
    """result.json 行级自定义源过滤，规则与 _custom_visible 一致。

    返回过滤后的行；整行都来自停用/已删除的自定义源时返回 None。
    """
    if enabled is None:
        return row
    streams = row.get("streams") or []
    if not any(isinstance(s, dict) and s.get("custom") for s in streams):
        return row
    kept = [
        s for s in streams
        if not (isinstance(s, dict) and s.get("custom"))
        or str(s.get("source") or "") in enabled
    ]
    if len(kept) == len(streams):
        return row
    if not kept:
        return None
    return dict(row, streams=kept)


def _module_visible(channels: list[Channel], settings: Settings) -> list[Channel]:
    """订阅输出按启用的模块过滤：关掉的分组立刻消失，不用重新采集。

    同时摘掉停用/已删除自定义源的残留线路（_custom_visible）。
    """
    disabled = _module_disabled_names(settings)
    if disabled:
        channels = [c for c in channels if display_module(c.group) not in disabled]
    return _custom_visible(channels, settings)


def _main_visible(channels: list[Channel], settings: Settings) -> list[Channel]:
    """主订阅可见集：启用的模块 + 少儿轮播子开关 + 去掉「不进主订阅」的模块。

    主链接（/playlist.m3u、/txt）用它；自选订阅不走这里——自选链接按参数
    从已采集数据里挑模块，不受模块开关和「进主订阅」勾选影响。
    """
    channels = _kids_visible(_module_visible(channels, settings), settings)
    excluded = set(settings.main_exclude)
    if excluded:
        channels = [c for c in channels if display_module(c.group) not in excluded]
    return channels


def _mod_tokens(query: str) -> list[str]:
    """从查询串里读自选订阅的 mod 参数（逗号分隔，逐段 URL 解码）。"""
    tokens: list[str] = []
    for part in str(query or "").split("&"):
        key, sep, value = part.partition("=")
        if key != "mod" or not sep:
            continue
        for raw in value.split(","):
            tok = unquote(raw).strip()
            if tok:
                tokens.append(tok)
    return tokens


def _sub_id(query: str) -> str:
    """从查询串里读预设订阅的 sub 参数（预设 id）。"""
    for part in str(query or "").split("&"):
        key, sep, value = part.partition("=")
        if key == "sub" and sep:
            return unquote(value).strip()
    return ""


def _preset_error(title: str) -> dict:
    if title == "mod":
        return {
            "error": "自选订阅链接已改为按预设生成",
            "hint": "旧的 ?mod= 链接已停用；请到面板「自选订阅」勾选模块、保存为预设后，复制新生成的 ?sub= 链接",
        }
    return {
        "error": "自选订阅预设不存在或已删除",
        "hint": "预设删除后链接立即失效；请到面板「自选订阅」重新保存一个预设并复制新链接",
    }


def _preset_view(channels: list[Channel], settings: Settings, sub_id: str):
    """按预设 id 过滤频道；返回 (channels, error)。预设不存在 / 没频道都算失效。"""
    preset = next((p for p in settings.custom_subs if str(p.get("id") or "") == sub_id), None)
    if preset is None:
        return [], _preset_error("missing")
    wanted = {token_module(t) for t in (preset.get("mods") or [])}
    wanted.discard("")
    channels = _kids_visible(_custom_visible(channels, settings), settings)
    channels = [c for c in channels if display_module(c.group) in wanted]
    if not channels:
        return [], {
            "error": "自选订阅没有可用频道",
            "hint": "所选模块当前没有已采集的频道；如果模块采集开关已关闭，请先打开并更新一次",
        }
    return channels, {}


def _kids_visible(channels: list[Channel], settings: Settings) -> list[Channel]:
    """动画轮播子开关：只在少儿分组里剔台，不改其它模块的内容。

    子开关走输出层过滤，和隐藏台一样点完保存就生效，不用等下一轮采集。
    """
    if settings.kids_cartoons:
        return channels
    from .kids import KIDS_MODULE, classify

    return [
        c for c in channels
        if display_module(c.group) != KIDS_MODULE or classify(c.name) != "cartoon"
    ]


def _row_module_visible(row: dict, disabled: set[str]) -> bool:
    """「我的频道」的 result.json 行按模块过滤，规则与订阅 _module_visible 一致。

    result.json 里每行是 dict（group 为展示模块名），不是 Channel 对象，所以单独
    走这一层，但判断逻辑一样：group 归一后不在关闭集合里就留下。
    """
    if not disabled:
        return True
    return display_module(str(row.get("group") or "")) not in disabled


def _visible_stats(result: dict, settings: Settings) -> dict:
    """按当前启用模块 / 隐藏 / 少儿轮播过滤后，实际会对外的频道、流数与画质。

    顶部四张卡以前直接读上一轮报告的 channels_matched / published，关掉一个
    模块后数字要等下一轮重新生成才变，和「我的频道」、实际拉到的订阅对不上。
    这里按与 /api/channels、订阅相同的过滤链现算，改完开关马上一致。
    """
    hidden = set(settings.hidden)
    disabled = _module_disabled_names(settings)
    custom_enabled = _enabled_custom_names(settings)
    channels = 0
    streams_count = 0
    grades: dict[str, int] = {}
    for row in result.get("channels", []) or []:
        if str(row.get("name") or "") in hidden:
            continue
        if not _row_module_visible(row, disabled):
            continue
        if not _row_kids_visible(row, settings):
            continue
        row = _row_custom_visible(row, custom_enabled)
        if row is None:
            continue
        streams = [
            s for s in (row.get("streams") or [])
            if s.get("url") or s.get("slug")
        ]
        if not streams:
            continue
        channels += 1
        for stream in streams:
            streams_count += 1
            grade = str(stream.get("grade") or "") or "未知"
            grades[grade] = grades.get(grade, 0) + 1
    return {"channels": channels, "streams": streams_count, "grades": grades}


def _row_kids_visible(row: dict, settings: Settings) -> bool:
    """「我的频道」行级少儿动画过滤，与订阅的 _kids_visible 同规则。"""
    if settings.kids_cartoons:
        return True
    from .kids import KIDS_MODULE, classify

    return (
        display_module(str(row.get("group") or "")) != KIDS_MODULE
        or classify(str(row.get("name") or "")) != "cartoon"
    )


def _kids_only(channels: list[Channel], settings: Settings) -> list[Channel]:
    """从已过滤的频道表里派生少儿订阅（输出层视图，不落盘、不改原始数据）。

    两组：官方少儿台 + 第三方动画轮播（后者可在面板单独关）。返回的仍是原
    Channel 对象——group 保持真实值，线路表按它建索引，改了会播不了。
    """
    from .kids import kids_channels

    return kids_channels(channels, include_cartoons=settings.kids_cartoons)


def _ysp_resolver(slug: str, ip_mode: str = "auto") -> tuple[str, str]:
    """中转层拿不到频道表之外的地址，这里的解析器只认 ysp 里的台。

    ``ip_mode`` 是央视频模块的地址族三态：auto/ipv4/ipv6。
    """
    from . import ysp

    row = ysp.CHANNEL_BY_SLUG.get(slug.lower())
    if row is None:
        raise RelayError(f"未知频道: {slug}")
    url, _, _ = ysp.resolve(row[2], row[3], row[4], attempts=2, pause=0.4, ip_mode=ip_mode)
    return url, ysp.UA


def _ysp_cooling() -> bool:
    """央视频出口是否正处在上游限流冷却（8 次拒绝后停 30 秒）。

    只给 relay 在「手里没有可用地址」时看一眼；正在播的台仍用旧地址顶住。
    延迟导入，避免把网络层提前拉进服务模块。
    """
    from . import ysp

    return ysp.denied()


def _ysp_family_waits() -> dict[str, int]:
    """央视频两族各自的冷却剩余秒数；面板黄条据此区分 IPv4 / IPv6 / 双限流。"""
    from . import ysp

    return ysp.family_waits()


def migu_pid(slug: str) -> str:
    """``m:<pid>`` → pid。不是咪咕 slug 返回空串。"""
    return slug[2:] if slug.startswith("m:") and slug[2:].isdigit() else ""


def migu_ticket(slug: str, settings: Settings) -> str:
    """给咪咕频道换一张当前有效的调度地址。

    账号、画质、H.265 都只在这里参与换票，不写进地址、日志或订阅。
    返回的是**未请求过**的调度地址——交给播放器后，由平台按播放器的
    网络就近调度，这一步是外省流畅的关键（见 migu 模块说明）。
    """
    from . import migu
    from .net import HttpClient

    pid = migu_pid(slug)
    if not pid:
        raise RelayError(f"不是咪咕频道: {slug}")
    return migu.ticket(
        pid,
        settings.migu_rate,
        user_id=settings.migu_user_id,
        token=settings.migu_token,
        h265=settings.migu_h265,
        client=HttpClient(timeout=12, retries=1, ip_mode=settings.module_ip_mode("咪咕视频")),
    ).url


def migu_edge_url(slug: str, settings: Settings) -> str:
    """换票后请求调度地址读一次 302，返回真实节点地址（给播放器直连）。

    读不到可用节点时返回空串，调用方回落到 relay 代取。账号、画质只在这里
    参与换票，不写进返回的地址。
    """
    from . import migu
    from .net import HttpClient

    client = HttpClient(timeout=6, retries=1, ip_mode=settings.module_ip_mode("咪咕视频"))
    return migu.edge_location(migu_ticket(slug, settings), client=client)


def live_target(raw_slug: str) -> tuple[str, str] | None:
    """判断 ``/live/<slug>.m3u8`` 里的 slug 该交给谁，返回 ``(key, 展示名)``。

    三套 slug 并存：

    - ``cctv1`` 这类：央视频的台，要现换票，地址不在 URL 里；
    - ``o:<base64>`` 这类：官方源（运营商 IPTV 等），上游地址整条编在 slug 里；
    - ``c:<base64>`` 这类：**频道级**，一个地址对应这个台的几条线路，具体走哪条
      由中转层现场决定（见 ``State._resolve``）。

    只认前者的话，官方源接进来之后所有台都会回 404「未知频道」，播放器那边
    看到的就是「源服务器返回错误」——0.9.13 就是这么翻车的。播放器还会把
    ``o:`` 编码成 ``o%3A``，所以进来先还原。
    """
    from . import ysp
    from .relay import static_url

    key = unquote(raw_slug)
    if migu_pid(key):
        # 咪咕频道按 pID 现换票，名字从频道表拿（拿不到就用编号，不影响播放）
        from . import migu

        label = migu.name_of(key[2:]) or f"咪咕-{key[2:]}"
        return key, label
    row = ysp.CHANNEL_BY_SLUG.get(key.lower())
    if row is not None:
        return key.lower(), row[1]
    name = channel_name(key)
    if name:
        return key, name
    if static_url(key):
        return key, ("运营商源" if key.startswith("o:") else "上游源")
    return None


class State:
    """进程内共享状态。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.lock = threading.Lock()
        self.running = False
        self.last_started = ""
        self.last_finished = ""
        self.last_error = ""
        # 本轮（或上一轮）更新的目标模块：空字符串 = 全量；面板据此在对应卡片上
        # 显示「更新中…」和进度，避免点了「更新此源」看起来没反应。
        self.update_module = ""
        self.update_measure = False
        # 定时任务已执行到的整点槽（任务名 → "YYYY-MM-DD HH"）：同一整点只跑一次，
        # 上一条更新还在跑时下一条 15 秒后重试，直到本小时内跑掉或跨过整点。
        self.sched_done: dict[str, str] = {}
        self.last_duration: float | None = None
        self._run_started = 0.0
        self.report: dict = {}
        self.logs: list[str] = []
        # ---- 频道级线路表 ----
        # slug（``c:...``）→ 这个台的几条线路，按质量排好序。线路本身不存
        # 在这里，而是每次 latest.json 变了就从里面重建：更新一轮之后哪条线路
        # 好哪条坏全变了，留着旧的等于拿上一轮的结论播这一轮。
        self._lines: dict[str, list[tuple[str, str, str]]] = {}
        self._lines_mtime = 0.0
        self._lines_lock = threading.Lock()
        # slug → 当前在用第几条。轮换是「失败驱动」的：只有上游真的拒了才往下
        # 走一条，正常播放不会自己漂移。
        self._line_at: dict[str, int] = {}
        self._line_lock = threading.Lock()
        # slug → 上次记「换线」日志的时刻，同一台 30 秒只记一条
        self._line_note: dict[str, float] = {}
        # 播放器「预览图/检测可用性」会把几十个台挨个点一遍。按客户端先挡一道，
        # 别让多设备各扫几个的流量汇聚起来把出口打进限流。
        self.scan_guard = ScanGuard()
        # 清单由本机取（用上游认的 UA），分片默认让播放器直连 CDN
        self.relay = Relay(
            self._resolve,
            prefetch_every=settings.playlist_ttl,
            cache_bytes=int(settings.relay_cache_mb * 1024 * 1024),
            mode=settings.play_mode,
            auto_switch=settings.auto_switch,
            upstream_denied=_ysp_cooling,
            plain_http=settings.ysp_plain,
            relay_ysp=settings.ysp_relay,
            ysp_ip_mode=settings.module_ip_mode("央视频"),
        )
        self.epg = Epg(settings.data_dir, settings.epg_source, settings.epg_ttl_hours)
        self.logos = Logos(settings.data_dir / "logos")
        # 飞牛影视专用：把台标换成已验证的公网直链（面板开关，默认关）。
        # 结果落盘，重启不用重跑；没验证过的台回退本机 /logo，不会写坏地址。
        self.remote_logos = RemoteLogos(settings.data_dir / "logo_remote.json")
        # 这条宽带是哪里的：只用于面板展示和你自己判断该开哪些源，
        # 采集流程一概不看它 —— 识别失败也不会少一个台。
        self.region: dict = {}
        self._region_lock = threading.Lock()
        self._region_busy = False
        # 「清单冻住」这类事只在这里看得见，接到面板的运行日志里
        self.relay.attach_log(self.log)

    def log(self, message: str) -> None:
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {message}"
        print(line, flush=True)
        with self.lock:
            self.logs.append(line)
            # 600 行原始缓冲：面板「运行日志」按模块分区时从这里面筛，
            # 官方源 91 行逐条日志不至于把其它模块的记录挤没
            self.logs = self.logs[-600:]

    # ---------------- 频道级线路 ----------------
    def _ensure_lines(self) -> None:
        """按 ``latest.json`` 重建线路表；文件没变就什么也不做。

        为什么不常驻内存一次性建好：每轮更新之后「哪条线路好」全变了，而
        latest.json 是唯一写这份结论的地方。用 mtime 判断，比在每个更新出口
        都去通知一遍可靠——手动跑一次 CLI、换个容器重建，这里都能跟上。
        """
        path = self.settings.data_dir / "latest.json"
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return
        if mtime == self._lines_mtime:
            return
        with self._lines_lock:
            if mtime == self._lines_mtime:
                return
            lines: dict[str, list[tuple[str, str]]] = {}
            result = load_result(self.settings) or {}
            for row in result.get("channels") or []:
                name = str(row.get("name") or "")
                if not name:
                    continue
                items: list[tuple[str, str]] = []
                for item in row.get("streams") or []:
                    url = str(item.get("url") or "").strip()
                    slug = str(item.get("slug") or "").strip()
                    if not url and not slug:
                        continue
                    items.append((url, slug))
                if items:
                    # 顺序就是更新时算好的质量排序，第一条最该用
                    group = str(row.get("group") or "")
                    lines[channel_slug(name, group)] = items
            self._lines = lines
            self._lines_mtime = mtime
            self._line_at.clear()

    def _resolve(self, slug: str, rotate: bool = False) -> tuple[str, str]:
        """给中转层解析一条线路。

        频道级 slug（``c:``）：这个台挂着几条源，按顺序取当前这条；``rotate``
        表示刚被上游拒了，换下一条。换到头就回到第一条——比「所有线路都试过
        就报错」好：上游的 403 大多是按 IP、按分钟计的，绕一圈回来往往就好了。

        其它 slug（央视频的 ``cctv1``）：交给原来的解析器，它要现换票。
        """
        # 裸咪咕 slug（订阅里只有一条线路、没法做频道级 failover 时写的就是
        # /live/m:<pid>）：没有 c: 线路表可查，直接按 pID 现换票交给 relay 取清单。
        # 不处理的话会掉进下面的 _ysp_resolver，咪咕台全部解析失败。
        if migu_pid(slug):
            return migu_ticket(slug, self.settings), self.settings.user_agent

        name = channel_name(slug)
        if not name:
            return _ysp_resolver(slug, ip_mode=self.settings.module_ip_mode("央视频"))

        self._ensure_lines()
        items = self._lines.get(slug) or []
        if not items:
            raise RelayError(f"{name} 暂时没有可用线路（结果可能已过期，等下一轮更新）")

        with self._line_lock:
            if rotate and len(items) > 1:
                self._line_at[slug] = (self._line_at.get(slug, 0) + 1) % len(items)
            idx = self._line_at.get(slug, 0) % len(items)
            moved = rotate and len(items) > 1
            now = time.time()
            # 同一台 30 秒只记一条：上游按 IP 限流时，几十条请求会连着换线，
            # 每条都写日志等于把面板刷满，真正要看的错误反而被冲走
            if moved and now - self._line_note.get(slug, 0.0) >= 30.0:
                self._line_note[slug] = now
                quiet = False
            else:
                quiet = True
        if moved and not quiet:
            self.log(f"[换线] {name} 改用第 {idx + 1}/{len(items)} 条线路")

        url, inner = items[idx]
        if url:
            # 官方源（运营商的 IPv6 边缘）认机顶盒同款 UA；聚合源用采集时那个
            # 浏览器 UA —— 采集阶段就是用它取到清单的，说明上游认。
            ua = static_ua() if inner.startswith("o:") else self.settings.user_agent
            return url, ua
        if migu_pid(inner):
            # 走 relay 取清单时用采集验证过的浏览器 UA。咪咕最终节点清单对 UA
            # 挑剔，空 UA 会落到默认 qqlive、取不到——这里必须显式带浏览器 UA。
            return migu_ticket(inner, self.settings), self.settings.user_agent
        return _ysp_resolver(inner, ip_mode=self.settings.module_ip_mode("央视频"))

    def primary_migu_pid(self, slug: str) -> str:
        """这个台的首选线路是不是咪咕，是就返回它的 pID。

        只在咪咕排在第一条时才让播放器就近取流。咪咕排后面当备用时返回空，
        交给中转层按正常顺序处理——那种情况下它只是兜底，不该抢首选的位置。
        """
        # 直接访问 /live/m:<pid>.m3u8 的，本身就是咪咕
        if migu_pid(slug):
            return migu_pid(slug)
        name = channel_name(slug)
        if not name:
            return ""
        self._ensure_lines()
        items = self._lines.get(slug) or []
        if not items:
            return ""
        _url, inner = items[0]
        return migu_pid(inner)

    # ---------------- 这条宽带是哪里的 ----------------
    def refresh_region(self, force: bool = False) -> dict:
        """识别省份 / 运营商 / IPv6，结果缓存在 output/region.json。

        放在后台线程跑：两次外部接口 + IPv6 探测最坏要七八秒，不能卡住启动。
        识别不出来也无所谓，面板上少一行字而已，采集和播放完全不受影响。
        """
        with self._region_lock:
            if self._region_busy:
                return self.region
            self._region_busy = True
        try:
            info = detect(
                self.settings.data_dir,
                manual_province=self.settings.region_hint,
                manual_isp=self.settings.isp_hint,
                force=force,
            )
        except Exception as exc:                     # noqa: BLE001 - 识别失败不算错误
            info = {"ok": False, "note": "没能识别出运营商（不影响使用）"}
            self.log(f"[网络] 识别宽带信息失败：{type(exc).__name__}")
        with self._region_lock:
            self._region_busy = False
            self.region = info
        if info.get("ok"):
            self.log(f"[网络] 检测到 {info.get('note')}")
        return info

    # ---------------- 设置 ----------------
    def current_settings(self, result: dict | None = None) -> dict:
        s = self.settings
        return {
            "interval_hours": s.interval_hours,
            # 央视频独立更新时刻（"HH:MM" 列表）；空 = 跟随全局全量更新
            "ysp_times": s.ysp_times,
            # 真实抽测时刻（"HH:MM" 列表）；空 = 关闭抽测，缺省每天 02:00
            "measure_times": s.measure_times,
            "playlist_ttl": s.playlist_ttl,
            "cache_mb": int(s.relay_cache_mb),
            "play_mode": s.play_mode,
            # 央视频分片经本机转发（默认开）。关掉才回到播放器直连 CDN。
            "ysp_relay": s.ysp_relay,
            # 直连时把分片降成 http（老旧电视盒子 TLS 兼容）；转发时无意义。
            "ysp_plain": s.ysp_plain,
            "auto_region": s.auto_region,
            "region": s.region_hint,
            "isp": s.isp_hint,
            "auto_switch": s.auto_switch,
            "public_url": s.public_url,
            # 台标基地址：留空 = 跟对外地址走（局域网订阅就是局域网地址）。
            # 飞牛影视不认私网图，需要填成公网 https 域名。
            "logo_base": s.logo_base,
            # 飞牛影视台标开关：开了就把 tvg-logo 换成已验证的公网直链。
            "fly_logo": s.fly_logo,
            # 换台预热（只对央视频）：面板勾选即生效，随订阅地址即时更新。
            "warm_next": s.warm_next,
            # 只读：面板据此在每个地址后面带上密码段，前端不允许写回
            "secret": s.secret,
            "epg_url": s.epg_url,
            "epg_source": s.epg_source,
            "hidden": s.hidden,
            # 「不进主订阅」名单（采集照常、只供自选订阅）；缺省空 = 全部进主订阅
            "main_exclude": s.main_exclude,
            # 自选订阅预设：[{id, name, mods}]，面板下方「自选订阅」区读写
            "custom_subs": s.custom_subs,
            # 「数据源」页：所有源模块 + 面板关掉的名字（只读，改走 btnModuleSave）
            "modules": _module_catalog(s, result),
            "disabled_modules": s.disabled_modules,
            # 每个模块的地址族三态（auto/ipv4/ipv6），给面板弹窗回显
            "module_ip_mode": s.module_ip_modes(),
            "migu_enabled": s.migu_enabled,
            # 账号非零即可：令牌本身绝不回传给面板，防止被截图/代理日志带走。
            "migu_account_set": bool(s.migu_user_id and s.migu_token),
            "migu_user_id": s.migu_user_id,
            "migu_rate": s.migu_rate,
            "migu_h265": s.migu_h265,
            "migu_client_dispatch": s.migu_client_dispatch,
            "migu_edge_dispatch": s.migu_edge_dispatch,
            "migu_refresh": s.migu_refresh_minutes,
            # 少儿频道模块的开关（主开关 + 动画轮播子开关）
            "kids_enabled": s.kids_enabled,
            "kids_cartoons": s.kids_cartoons,
            # 「聚合源-优选IP」扫描源开关（默认关，面板开启）
            "pes_enabled": s.pes_enabled,
        }

    def set_hidden(self, names: list[str], hidden: bool) -> list[str]:
        """隐藏 / 恢复若干频道，立刻落盘。

        对外的 m3u / txt 是每次请求现拼的，所以改完播放器重新拉一次列表就生效，
        不用重新采集（采集是零请求的，但也没必要为改个显示多跑一轮）。
        """
        from .settings import clean_names

        current = set(self.settings.hidden)
        for name in clean_names(names):
            if hidden:
                current.add(name)
            else:
                current.discard(name)
        value = sorted(current)
        write_panel(self.settings.panel_path, {"hidden": value})
        self.settings.panel["hidden"] = value
        return value

    def _refresh_warm_map(self) -> None:
        """把「订阅顺序里下一个央视频台」同步给中转层（预热开关热切换用）。

        正常路径在 ``_playlist`` 拼订阅时顺手刷新；面板勾选/取消预热时不等下次
        拉订阅，这里按当前设置立刻重算一次。读本地结果文件，不发网络。
        """
        try:
            result = load_result(self.settings) or {}
            channels = _channels_from_result(result)
            channels = _module_visible(_visible(channels, self.settings.hidden), self.settings)
            channels = _kids_visible(channels, self.settings)
            self.relay.set_neighbor_map(
                warm_neighbors(channels) if self.settings.warm_next else {}
            )
        except Exception:  # noqa: BLE001 - 热切换失败不该拖垮保存接口
            pass

    def apply_settings(self, values: dict) -> dict:
        """面板提交的设置：落盘 + 当场生效，不用重启容器。

        密码是唯一会「当场把自己关在门外」的一项：改完之后旧地址立刻失效，
        所以校验放在这里，不合法就抛 ValueError（接口回 400），不做静默修正。
        """
        clean = coerce_panel(values)
        was_kids_on = bool(self.settings.kids_enabled)
        # 面板保存时整张表单都会一起提交（省份页的「保存」也带着节目单源、预热开关）。
        # 没变过的项不该触发清缓存 / 重建 / 联网：以前每次保存都会把节目单清掉重下，
        # 撞上后台正在下载/解析（epg.pw 那份几兆、几十秒）时 clear() 还会等锁，
        # 表现就是点了保存半天按钮才回来。这里先记下旧值，只对真正变了的项动手。
        old_epg = self.settings.epg_source
        old_region = self.settings.region_hint
        old_isp = self.settings.isp_hint
        old_warm = bool(self.settings.warm_next)
        old_main = sorted(self.settings.main_exclude)
        old_carous = bool(self.settings.kids_cartoons)
        if "secret" in clean:
            clean["secret"] = clean_secret(clean["secret"])
        # 账号 ID 留空 = 清空账号，令牌也一起清掉（避免留下孤立的无效令牌）
        if "migu_user_id" in clean and not clean["migu_user_id"]:
            clean["migu_token"] = ""
        if clean:
            # module_ip_mode 是「每个模块一个键」的字典，面板一次只提交当前模块。
            # 直接覆盖会把别的模块已存的地址族清掉（它们会悄悄退回 auto），
            # 所以这里按模块合并，只改提交了的那一项。
            if "module_ip_mode" in clean:
                from .settings import merge_ip_modes

                clean["module_ip_mode"] = merge_ip_modes(
                    self.settings.panel.get("module_ip_mode"), clean["module_ip_mode"]
                )
            write_panel(self.settings.panel_path, clean)
            self.settings.panel.update(clean)
            if "kids_enabled" in clean and self.settings.kids_enabled and not was_kids_on:
                # 刚打开少儿：单独抓一轮，主订阅立刻就有少儿分组，
                # 不用等下一个定时全量周期；已有任务在跑就跳过，下一轮自然会带上。
                from .kids import KIDS_MODULE

                if self.trigger(KIDS_MODULE):
                    self.log("[少儿] 已开启，正在单独抓一轮少儿频道")
            self.relay.configure(
                prefetch_every=self.settings.playlist_ttl,
                cache_bytes=int(self.settings.relay_cache_mb * 1024 * 1024),
                mode=self.settings.play_mode,
                auto_switch=self.settings.auto_switch,
                plain_http=self.settings.ysp_plain,
                relay_ysp=self.settings.ysp_relay,
                ysp_ip_mode=self.settings.module_ip_mode("央视频"),
            )
            warm_changed = (
                ("warm_next" in clean and bool(self.settings.warm_next) != old_warm)
                or ("main_exclude" in clean and sorted(self.settings.main_exclude) != old_main)
                or ("kids_enabled" in clean and bool(self.settings.kids_enabled) != was_kids_on)
                or ("kids_cartoons" in clean and bool(self.settings.kids_cartoons) != old_carous)
            )
            if warm_changed:
                # 勾上/取消立刻同步预热映射，不等下一次拉订阅
                self._refresh_warm_map()
            if "epg_source" in clean and self.settings.epg_source != old_epg:
                # 真的换了节目单源才清旧的重建，免得播放器拿到对不上的节目单
                self.epg.source = self.settings.epg_source
                self.epg.clear()
                names = self._channel_names()
                if self.epg.source and names:
                    threading.Thread(target=self._warm_epg, args=(names,), daemon=True).start()
            region_changed = (
                ("region" in clean and self.settings.region_hint != old_region)
                or ("isp" in clean and self.settings.isp_hint != old_isp)
            )
            if region_changed:
                # 改了省份/运营商：重新识别，并按新组合拉一次本省清单。
                # 放后台跑，别让面板保存卡在一个网络往返上。
                threading.Thread(target=self._apply_region_change, daemon=True).start()
        return self.current_settings()

    def _apply_region_change(self) -> None:
        """面板改了省/运营商：重新识别 + 按新组合拉一次本省清单。"""
        from .autoregion import refresh as refresh_auto

        try:
            self.refresh_region(force=True)
            refresh_auto(self.settings, log=self.log)
        except Exception as exc:                     # noqa: BLE001 - 面板操作不该抛到线程外
            self.log(f"[自动源] 按选定省份取源失败：{type(exc).__name__}")

    def _channel_names(self) -> list[str]:
        result = load_result(self.settings) or {}
        names = [str(c.get("name") or "") for c in result.get("channels", []) or []]
        return [n for n in names if n]

    def warm_remote_logos(self, names: list[str] | None = None) -> None:
        """把所有台的公网台标验证排进后台（飞牛影视开关打开时调）。

        只在开关打开时才有意义：关着的时候订阅写本机 ``/logo``，没人用这些
        直链。已验证过且在有效期内的台会被跳过，所以重复调用没有代价。
        """
        try:
            todo = names if names is not None else self._channel_names()
            if not todo:
                return
            before = self.remote_logos.stats().get("ready", 0)
            self.remote_logos.warm(todo)
            stats = self.remote_logos.stats()
            if stats.get("busy"):
                self.log(
                    f"[飞牛台标] 开始验证 {len(todo)} 个台的公网图（已有 {before} 个可用）；"
                    "验证完刷新订阅即可生效"
                )
        except Exception as exc:  # noqa: BLE001 - 面板操作不该抛到线程外
            self.log(f"! 飞牛台标准备失败：{type(exc).__name__}")

    def _warm_epg(self, names: list[str]) -> None:
        if not names:
            return
        try:
            mapping = self.epg.build(names)
            self.log(
                f"[节目单] 对上 {len(mapping)}/{len(names)} 个频道"
                + ("" if mapping else "（节目单源里没有这些台，或源不可达）")
            )
        except Exception as exc:  # noqa: BLE001
            self.log(f"! 节目单构建失败：{exc}")

    # ---------------- 更新 ----------------
    def trigger(
        self,
        module: str = "",
        *,
        measure: bool = False,
        skip_modules: tuple[str, ...] = (),
        source: str = "",
    ) -> bool:
        """异步触发一次更新，已有任务在跑时返回 False。

        ``module`` 非空时只重采这一个模块，其它模块沿用上一轮结果。
        ``measure=True`` 时这一轮做真实抽测（码率/测速）；``skip_modules``
        用于全量更新跳过按独立整点更新的模块。``source`` 只用于日志标注来源。
        """
        # 旧名 / 底层源名都归一到展示模块名（如「运营商官方源」→「湖北移动源」）
        module = display_module(module) if str(module or "").strip() else ""
        with self.lock:
            if self.running:
                return False
            self.running = True
            self.update_module = module
            self.update_measure = bool(measure)
            self._run_started = time.monotonic()
            self.last_started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        threading.Thread(
            target=self._run,
            args=(module, bool(measure), tuple(skip_modules), source),
            daemon=True,
        ).start()
        return True

    def _run(
        self,
        module: str = "",
        measure: bool = False,
        skip_modules: tuple[str, ...] = (),
        source: str = "",
    ) -> None:
        if source:
            self.log(f"[定时] {source}：开始更新")
        try:
            report = run_update(
                self.settings,
                log=self.log,
                only_module=module,
                skip_modules=skip_modules,
                measure=measure,
            )
            with self.lock:
                self.report = report.as_dict()
                self.last_error = ""
        except Exception as exc:  # noqa: BLE001 - 服务不能因一次失败退出
            with self.lock:
                self.last_error = f"{type(exc).__name__}: {exc}"
            self.log(f"! 更新失败：{self.last_error}")
        finally:
            with self.lock:
                self.running = False
                self.last_duration = (
                    round(time.monotonic() - self._run_started, 1) if self._run_started else None
                )
                self.last_finished = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        threading.Thread(target=self._warm_assets, daemon=True).start()

    def _warm_assets(self) -> None:
        """更新完顺手把节目单和台标备好，播放器来要时不用等。"""
        names = self._channel_names()
        if not names:
            return
        self._warm_epg(names)
        try:
            got = self.logos.prefetch(names)
            if got:
                self.log(f"[台标] 缓存 {got} 个")
        except Exception as exc:  # noqa: BLE001
            self.log(f"! 台标缓存失败：{exc}")


def make_handler(state: State):
    settings = state.settings

    class Handler(BaseHTTPRequestHandler):
        server_version = f"hd-iptv/{__version__}"
        protocol_version = "HTTP/1.1"

        # ---------------- 基础工具 ----------------
        def _send(
            self,
            code: int,
            body: bytes,
            ctype: str,
            extra: dict | None = None,
            cache: str | None = None,
        ) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", cache or "no-cache")
            self.send_header("Accept-Ranges", "bytes")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    # 播放器拖动进度或切台时会直接断开，不是错误，别刷栈
                    self.close_connection = True

        def _json(self, payload, code: int = 200) -> None:
            self._send(code, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _file(self, path: Path, ctype: str, download: str = "", cache: str | None = None) -> None:
            if not path.exists():
                self._json({"error": "结果尚未生成，请先更新一次", "path": str(path)}, 404)
                return
            extra = {"Content-Disposition": f'inline; filename="{download}"'} if download else None
            self._send(200, path.read_bytes(), ctype, extra, cache)

        def _redirect(self, url: str) -> None:
            self.send_response(302)
            self.send_header("Location", url)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        def _base(self) -> str:
            """这次请求该用哪个对外地址。具体规则见模块里的 _public_base。"""
            return with_secret(_public_base(self.headers, settings.public_url), settings.secret)

        def _deny(self) -> None:
            """没带密码段时的回应。

            浏览器看到一页「身份认证失败」，播放器 / 脚本看到一段 JSON——两者都
            不透露密码本身，也不回 302 到别处（那等于告诉扫描器「这里有东西」）。
            """
            accept = (self.headers.get("Accept") or "").lower()
            if "text/html" in accept:
                page = (
                    "<!doctype html><html lang=\"zh-CN\"><meta charset=\"utf-8\">"
                    "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
                    "<title>身份认证失败</title>"
                    "<style>body{margin:0;min-height:100vh;display:flex;align-items:center;"
                    "justify-content:center;background:#fff;color:#1a1a1a;"
                    "font:16px/1.8 -apple-system,'Segoe UI',sans-serif}"
                    "div{text-align:center;padding:24px}h1{font-size:20px;font-weight:500;margin:0 0 12px}"
                    "p{margin:4px 0;color:#666;font-size:14px}"
                    "code{background:#f3f4f6;padding:2px 6px;border-radius:4px;color:#333}</style>"
                    "<div><h1>身份认证失败</h1>"
                    "<p>这个服务设了访问密码，地址里必须带密码段。</p>"
                    "<p>正确格式：<code>http://主机:端口/密码/</code></p></div></html>"
                )
                self._send(401, page.encode("utf-8"), "text/html; charset=utf-8")
                return
            self._json(
                {"error": "身份认证失败", "hint": "地址里需要带密码段：/<密码>/playlist.m3u"},
                401,
            )

        def _require(self) -> str | None:
            """校验访问密码，返回剥掉密码段之后的路由；不通过返回 None。

            设了密码就**全站**要求带：面板、订阅、清单、分片、台标、接口一个不漏。
            只保护订阅列表而不保护面板是没意义的——面板能改配置、能触发更新。
            """
            raw = urlsplit(self.path).path
            secret = settings.secret
            if not secret or raw == "/health":
                # /health 留给容器健康检查：它只回一句 ok，不含任何数据
                return raw
            for form in {secret, quote(secret, safe="")}:
                prefix = "/" + form
                if raw == prefix:
                    # 少了结尾的斜杠，页面里的相对路径会指到上一级去
                    self._redirect(prefix + "/")
                    return None
                if raw.startswith(prefix + "/"):
                    return raw[len(prefix) :] or "/"
            self._deny()
            return None

        # ---------------- 播放 ----------------
        def _client_key(self) -> str:
            """扫台防护的客户端标识：反代后的真实 IP + UA。"""
            fwd = (self.headers.get("X-Forwarded-For")
                   or self.headers.get("X-Real-IP") or "")
            ip = fwd.split(",")[0].strip() or self.client_address[0]
            ua = self.headers.get("User-Agent") or ""
            return f"{ip}|{ua}"

        def _live(self, slug: str) -> None:
            """返回改写后的播放清单。

            清单必须由本机取：上游只放行它自己的 UA，播放器拿自己的 UA 去要
            m3u8 会被回 403——这就是「列表里只有一个台能播」的老问题。
            取回来之后，清单里的分片地址默认换成上游绝对地址，让播放器**直连
            CDN**；经本机转发分片反而会被平台判成异常流量回 403（见 relay 模块
            开头的说明），所以这里不再代劳。
            """
            hit = live_target(slug)
            if hit is None:
                self._json({"error": f"未知频道: {slug}", "hint": "/api/live 可列出全部"}, 404)
                return
            key, name = hit

            # 播放器扫台先在本地挡住：10 秒内碰 6 个新频道就判定异常，
            # 之后 30 秒只允许这个客户端继续看它已经在看的台。
            # 一枪不打上游，出口额度留给真在播的人。
            allowed, retry = state.scan_guard.check(self._client_key(), key)
            if not allowed:
                body = json.dumps({
                    "error": "正在批量请求频道，已本地暂停新频道请求",
                    "retry_after": retry,
                    "hint": "关闭播放器的「检测可用性 / 预览图」后约 30 秒自动恢复；正在看的频道不受影响",
                }, ensure_ascii=False).encode("utf-8")
                self._send(429, body, "application/json; charset=utf-8",
                           {"Retry-After": str(retry)})
                return

            # 咪咕播放有三条路，优先级从高到低：
            #  1) edge_dispatch（默认）：服务端只请求调度域名读一次 302，把真实
            #     节点交给播放器直连，清单/分片走播放器网络。服务端不碰节点清单，
            #     所以 NAS 出口被节点回 661 时这条路仍能播——这是同机部署的可用路。
            #  2) client_dispatch（旧）：把未跳转的调度地址甩给播放器自己跳多层
            #     302，VLC 常常处理不好，保留给确认能用的场合。
            #  3) 都不开：走下面的 relay，本机取清单改写下发。
            # 任一路失败都回落到下一条，最后兜底 relay，不让单个源把频道整条搞没。
            # 只在首选线路就是咪咕时才走这些：咪咕当备用时仍走 relay 正常顺序。
            if settings.migu_enabled:
                top_pid = state.primary_migu_pid(key)
                if top_pid:
                    if settings.migu_edge_dispatch:
                        try:
                            node = migu_edge_url(f"m:{top_pid}", settings)
                            if node:
                                self._redirect(node)
                                return
                            state.log(f"[咪咕] {name} 调度地址没解析出节点，改用其它方式")
                        except Exception as exc:  # noqa: BLE001 - 换票失败回落其它线路
                            state.log(f"[咪咕] {name} 解析节点失败，改用其它方式：{exc}")
                    if settings.migu_client_dispatch:
                        try:
                            self._redirect(migu_ticket(f"m:{top_pid}", settings))
                            return
                        except Exception as exc:  # noqa: BLE001 - 换票失败回落其它线路
                            state.log(f"[咪咕] {name} 换票失败，改用其它源：{exc}")

            try:
                text, stale, seq = state.relay.playlist_info(key, self._base())
            except RelayError as exc:
                # 有旧清单就发旧的，绝不回 5xx：ExoPlayer 重试 5 次后会报错停住、
                # libVLC 直接放弃这个流，两者都不会再回来问第二次——那才是「卡死
                # 不自恢复」。发旧清单至少让轮询链保持，上游一恢复就自动接上。
                fallback = state.relay.last_known(key, self._base())
                if fallback is None:
                    self._json({"error": str(exc), "channel": name}, 502)
                    return
                text, stale, seq = fallback
                stale = True
                state.log(f"[{name}] 取不到新清单（{exc}），发最后一份顶住")
            except Exception as exc:  # noqa: BLE001 - 失败要给出可读原因
                fallback = state.relay.last_known(key, self._base())
                if fallback is None:
                    self._json({"error": f"{type(exc).__name__}: {exc}", "channel": name}, 502)
                    return
                text, stale, seq = fallback
                stale = True
                state.log(f"[{name}] 取清单异常（{type(exc).__name__}: {exc}），发最后一份顶住")
            # VLC / libVLC 内核（观屿、Ceau 等）读到清单最后一项就停，最新一整片
            # 要等下一片列出来才播得上，上游出长片时就「停一两秒再自己顺回去」。
            # 给这类播放器垫一层空片，让末项永远是垫片、并压低 TARGETDURATION。
            # 只改发给播放器的那份清单，不碰 relay 的窗口和上游取流。
            pad_mode = settings.pad_mode
            ua = self.headers.get("User-Agent") or ""
            did_pad = False
            if pad_mode == "on" or (pad_mode == "auto" and is_vlc_ua(ua)):
                pad_url = f"{self._base()}/pad.ts"
                padded = padded_playlist(text, pad_url)
                if padded is not None:
                    text = padded
                    did_pad = True

            # 这几个头是给人排查用的：F12 里看 /live/xxx.m3u8 的响应，
            # Seq 一直不动就是上游卡住了，Stale=1 表示这次给的是旧的那份，
            # Segs 是这次窗口里带了几片——正常应该在 3~8 之间往上长。
            self._send(
                200,
                text.encode("utf-8"),
                "application/vnd.apple.mpegurl; charset=utf-8",
                {
                    "X-HD-Seq": str(seq),
                    "X-HD-Stale": "1" if stale else "0",
                    "X-HD-Segs": str(text.count("#EXTINF")),
                    "X-HD-Pad": "1" if did_pad else "0",
                },
                cache="no-store",
            )

        def _playlist(self, *, kids_only: bool = False) -> None:
            """按请求现拼订阅列表。

            为什么不直接发 result.m3u：那份文件在更新时就把地址写死了，
            改了对外地址、套了反代都得等下一轮更新才生效。现拼的成本是
            几十个频道做一次字符串拼接，可以忽略。

            ``kids_only`` 走少儿派生视图（/kids.m3u）：只留少儿台、分组名统一
            显示成「少儿频道」。原始数据一行不改，也不影响普通订阅。
            """
            result = load_result(settings) or {}
            channels = _channels_from_result(result)
            if not channels:
                self._json(
                    {"error": "结果尚未生成，请先更新一次",
                     "hint": "面板右上角「立即更新」，或者等首轮采集跑完"},
                    404,
                )
                return
            # 面板上隐藏掉的台不出现在订阅里（原始数据还在，随时能恢复）
            channels = _visible(channels, settings.hidden)
            # 自选订阅：只认预设链接 ?sub=<预设id>（按 panel.json 里的预设查模块）。
            # 预设被删掉 / 改掉，链接立刻失效或跟着变；旧的 ?mod= 手选链接停用。
            query = urlsplit(self.path).query
            if _mod_tokens(query):
                self._json(_preset_error("mod"), 404)
                return
            sub_id = _sub_id(query)
            custom_view = bool(sub_id)
            if custom_view:
                channels, err = _preset_view(channels, settings, sub_id)
                if err:
                    self._json(err, 404)
                    return
            else:
                # 关掉的源模块整组摘掉。这一步按请求现做，改开关不用等下一轮更新。
                channels = _module_visible(channels, settings)
                # 少儿分组里的动画轮播单独开关；其它模块不受影响。
                channels = _kids_visible(channels, settings)
                if not kids_only:
                    excluded = set(settings.main_exclude)
                    if excluded:
                        channels = [
                            c for c in channels if display_module(c.group) not in excluded
                        ]
                        if not channels:
                            self._json(
                                {"error": "主订阅未包含任何模块",
                                 "hint": "到面板「源数据与订阅地址」给至少一个模块勾上「进主订阅」，或改用自选订阅链接"},
                                404,
                            )
                            return

            display_group = ""
            if kids_only:
                if not settings.kids_enabled:
                    self._json(
                        {"error": "少儿频道订阅已在面板关闭",
                         "hint": "数据源页 → 少儿频道 → 打开开关"},
                        404,
                    )
                    return
                channels = _kids_only(channels, settings)
                if not channels:
                    self._json(
                        {"error": "还没有采集到少儿频道",
                         "hint": "先更新一次数据；或检查少儿频道模块是否已开启"},
                        404,
                    )
                    return
                from .kids import KIDS_MODULE
                display_group = KIDS_MODULE

            # 换台预热：把「订阅顺序里的下一个央视频台」交给中转层。只有这里
            # 知道真实顺序（已经按模块分组排好），所以趁拼订阅时顺手刷新。
            # 少儿派生视图和自选订阅是另一套顺序，不参与。
            if not kids_only and not custom_view:
                state.relay.set_neighbor_map(
                    warm_neighbors(channels) if settings.warm_next else {}
                )

            base = self._base()
            # 台标和节目单都是**客户端**去拉的，不能写回环地址：用 127.0.0.1
            # 加订阅时播放地址没事（同一台机器），但这两个到了别的设备上就
            # 指向它自己，结果是「频道全有、图标全空、节目单全无」。
            # 这里统一换成本机局域网 IP。
            #
            # 另有「台标基地址」一项可手填（面板「运行设置」）：飞牛影视这类
            # 客户端由它自己的服务端拉台标，并且不接私网地址，局域网订阅的
            # 图标就全是灰块。填一个公网 https 域名进去，台标走公网、播放仍
            # 走内网，两边互不影响。填服务根地址即可，``/logo`` 和密码段
            # 都在这里补齐；用户要是直接贴了整条 ``.../logo`` 也认。
            logo_base = _logo_root(settings.logo_base, settings.secret, base)
            logo_base = _lan_fallback(logo_base)

            # 飞牛影视开关：把能确认有图的台改成公网直链。**没验证过的台
            # 一律不写**——写一条 404 不如让它回退本机（至少 VLC/Kodi 能看到）。
            # url_for 只查缓存、不现查，避免一条 m3u 等几十个超时。
            logo_remote: dict[str, str] = {}
            if settings.fly_logo:
                for ch in channels:
                    url = state.remote_logos.url_for(ch.name)
                    if url:
                        logo_remote[ch.name] = url

            epg_url = (settings.epg_url or "").rstrip("/")
            if not epg_url:
                epg_url = f"{base}/epg.xml" if base else ""
            epg_url = _lan_fallback(epg_url)
            text, _ = writers.render_m3u(
                channels,
                epg_url=epg_url,
                logo_base=logo_base,
                relay_base=base,
                tvg_ids=state.epg.mapping(),
                lines_per_channel=settings.lines_per_channel,
                failover=settings.failover,
                group_override=display_group,
                logo_remote=logo_remote,
            )
            self._send(
                200,
                text.encode("utf-8"),
                M3U_TYPE,
                {"Content-Disposition": 'inline; filename="hd-iptv.m3u"'},
            )

        def _warm(self, raw_slug: str) -> None:
            """/warm/<slug>：预热一个台（只排任务，不等结果）。

            给播放器用的：它知道遥控器的下一个是哪个台（可能跨分组、跨模块），
            比服务端按订阅顺序猜更准。回 202 表示「收到，后台在取」，播放器不必
            等，也不该根据响应做任何判断——预热失败只是换台慢一点，不影响能不能播。

            这条路径**不经过 scan_guard**：它由播放器在稳定播放后主动调用，不是
            扫台。真正防止被滥用的是 ``Relay.warm`` 自己的出口余量门槛和 20 秒
            单台间隔。
            """
            if not settings.warm_next:
                self._send(202, b"", "text/plain; charset=utf-8", cache="no-store")
                return
            # 允许直接把播放地址里的 /live/ 换成 /warm/ 发过来（带 .m3u8 也认），
            # 播放器不必自己拆扩展名。
            slug = unquote(raw_slug)
            if slug.lower().endswith(".m3u8"):
                slug = slug[: -len(".m3u8")]
            hit = live_target(slug)
            if hit is None:
                self._json({"error": f"未知频道: {slug}"}, 404)
                return
            state.relay.warm_async(hit[0])
            self._send(202, b"", "text/plain; charset=utf-8", cache="no-store")

        def _relay(self, path: str) -> None:
            """/relay/<slug>/p/<token>：转发子清单、分片和密钥。"""
            parts = path.strip("/").split("/")
            if len(parts) != 4 or parts[0] != "relay" or parts[2] != "p":
                self._json({"error": "地址格式应为 /relay/<slug>/p/<token>"}, 400)
                return
            # slug 里的 o: 会被播放器/浏览器编码成 o%3A，还原后再交出去，
            # 否则中转层认不出这是官方源的静态 slug
            try:
                code, ctype, body, extra = state.relay.resource(
                    unquote(parts[1]), parts[3], self.headers.get("Range", ""), self._base()
                )
            except RelayError as exc:
                self._json({"error": str(exc)}, 502)
                return
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
                return
            self._send(code, body, ctype, extra)

        def _epg(self) -> None:
            result = load_result(settings) or {}
            names = [str(c.get("name") or "") for c in result.get("channels", []) or []]
            names = [n for n in names if n]
            if not names:
                from .normalize import load_channels

                names = [c.name for c in load_channels(settings.channels_file)]
            data = state.epg.xml(names)
            if not data:
                self._json({"error": "节目单尚未生成", "detail": state.epg.error}, 404)
                return
            self._send(200, data, "application/xml; charset=utf-8", cache="public, max-age=1800")

        def _logo(self, path: str) -> None:
            name = unquote(path[len("/logo/") :])
            if name.lower().endswith(".png"):
                name = name[:-4]
            if not name:
                self._json({"error": "缺少频道名"}, 400)
                return
            data = state.logos.get(name)
            self._send(200, data, "image/png", cache="public, max-age=86400")

        _STATIC_TYPES = {
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".ico": "image/x-icon",
            ".woff2": "font/woff2",
        }

        def _static(self, path: str) -> None:
            """面板的静态资源，限定在 web/ 目录内。

            之前是两个写死的文件，加内置播放器要带 hls.js（约 400KB），
            写死就太蠢了。这里只放行白名单后缀，并且挡住 ../ 穿越。
            """
            rel = unquote(path[len("/static/") :]).lstrip("/")
            ctype = self._STATIC_TYPES.get(Path(rel).suffix.lower())
            if not rel or not ctype:
                self._json({"error": "not found", "path": path}, 404)
                return
            target = (WEB_DIR / rel).resolve()
            try:
                target.relative_to(WEB_DIR.resolve())
            except ValueError:
                self._json({"error": "not found", "path": path}, 404)
                return
            if not target.is_file():
                self._json({"error": "not found", "path": path}, 404)
                return
            # 面板脚本改动频繁，必须让浏览器每次都回来问；第三方库体积大、不常变
            cache = "public, max-age=604800" if rel.startswith("vendor/") else "no-cache"
            self._send(200, target.read_bytes(), ctype, cache=cache)

        def log_message(self, fmt: str, *args) -> None:  # 静音，避免刷屏
            return

        def handle_one_request(self) -> None:
            # 播放器切台、关页面时直接断开，是常态；不接住会往 stderr 刷一大段栈
            try:
                super().handle_one_request()
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

        # ---------------- 路由 ----------------
        def do_GET(self) -> None:  # noqa: N802
            path = self._require()
            if path is None:
                return

            if path in ("/", "/index.html"):
                self._file(WEB_DIR / "index.html", "text/html; charset=utf-8")
            elif path == "/pad.ts":
                # 垫片分片：纯 TS 空包，供 VLC 清单的「末项垫片」引用。走 _require
                # 校验（URL 带密码段），不受 pad_mode 限制——旧清单可能还引用着它。
                self._send(200, pad_body(), "video/mp2t", cache="public, max-age=86400")
            elif path.startswith("/static/"):
                self._static(path)
            elif path in ("/m3u", "/m3u8", "/playlist.m3u", "/list.m3u", "/result.m3u"):
                # .m3u8 是 HLS 媒体清单的扩展名，播放器会当成「单个直播流」解析，
                # 然后报「播放格式不受支持」——所以这个入口改成跳转到 .m3u
                if path == "/m3u8":
                    # 跳转目标要自己带上密码段：_redirect 给的是绝对路径，
                    # 不补的话浏览器会被送到 /playlist.m3u，当场被密码拦住。
                    self._redirect(f"{secret_prefix(settings.secret)}/playlist.m3u")
                else:
                    self._playlist()
            elif path in ("/kids.m3u", "/kids"):
                # 老版少儿专属地址的兼容别名，面板已不再展示；新用法是
                # 主订阅里按模块开关出现的「少儿频道」分组。
                self._playlist(kids_only=True)
            elif path.startswith("/warm/"):
                # 播放器主动指路（它比服务端更清楚遥控器的下一个是谁，可能跨
                # 分组）。只排后台任务，立刻回 202，播放器不该等也不该看结果。
                self._warm(path[len("/warm/") :])
            elif path in ("/txt", "/playlist.txt", "/result.txt"):
                result = load_result(settings) or {}
                channels = _visible(_channels_from_result(result), settings.hidden)
                query = urlsplit(self.path).query
                if _mod_tokens(query):
                    self._json(_preset_error("mod"), 404)
                    return
                sub_id = _sub_id(query)
                if sub_id:
                    channels, err = _preset_view(channels, settings, sub_id)
                    if err:
                        self._json(err, 404)
                        return
                else:
                    channels = _main_visible(channels, settings)
                if not channels:
                    self._json({"error": "结果尚未生成，或主订阅未包含任何模块"}, 404)
                    return
                text, _ = writers.render_txt(channels, relay_base=self._base(),
                                             lines_per_channel=settings.lines_per_channel,
                                             failover=settings.failover)
                self._send(200, text.encode("utf-8"), "text/plain; charset=utf-8")
            elif path in ("/json", "/result.json"):
                result = load_result(settings)
                if not result:
                    self._json({"error": "结果尚未生成，请先更新一次"}, 404)
                    return
                hidden = set(settings.hidden)
                custom_enabled = _enabled_custom_names(settings)
                rows = []
                for c in result.get("channels", []) or []:
                    if c.get("name") in hidden:
                        continue
                    row = _row_custom_visible(c, custom_enabled)
                    if row is not None:
                        rows.append(row)
                result = dict(result, channels=rows)
                if hidden:
                    result["hidden"] = sorted(hidden)
                self._json(result)
            elif path == "/epg.xml":
                self._epg()
            elif path.startswith("/logo/"):
                self._logo(path)
            elif path == "/api/status":
                result = load_result(settings) or {}
                relay_stats = state.relay.stats()
                pre = secret_prefix(settings.secret)
                log_module_names = _module_log_names(settings, result)
                self._json(
                    {
                        "version": __version__,
                        "running": state.running,
                        "last_started": state.last_started,
                        "last_finished": state.last_finished,
                        "last_error": state.last_error,
                        # 面板「更新此源」反馈：更新的是哪个模块（空=全量）、
                        # 已跑几秒（运行中）和上一轮总用时（完成后显示）
                        "update_module": state.update_module,
                        "update_elapsed": (
                            round(time.monotonic() - state._run_started, 1)
                            if state.running and state._run_started else None
                        ),
                        "last_duration": state.last_duration,
                        "generated_at": result.get("generated_at", ""),
                        "report": result.get("report", {}),
                        # 按当前启用的源 / 隐藏 / 少儿轮播现算的可见统计（顶部卡片用）
                        "stats": _visible_stats(result, settings),
                        "logs": state.logs[-40:],
                        # 运行日志按模块分区：每个模块各自最近 80 条，互不挤压
                        "log_sections": _log_sections(state.logs, log_module_names),
                        "log_modules": log_module_names,
                        "settings": state.current_settings(result),
                        "base": self._base(),
                        # 这条宽带是哪里的。只用于面板提示，采集流程不看它。
                        "region": state.region or {},
                        "epg": state.epg.stats(),
                        "logos": state.logos.stats(),
                        # 飞牛台标预热进度：面板据此显示「准备中 x/y」
                        "remote_logos": state.remote_logos.stats(),
                        # 上游被限流时面板要能说清楚，而不是只让用户看到画面卡住
                        "relay": {
                            "mode": relay_stats.get("mode", "direct"),
                            "failures": relay_stats["failures"],
                            "dns_failures": relay_stats.get("dns_failures", 0),
                            "stale_served": relay_stats["stale_served"],
                            "throttled": relay_stats.get("throttled", 0),
                            "blocked_for": relay_stats.get("blocked_for", 0),
                            # 央视频按族冷却剩余秒数：黄条据此说明是 IPv4、IPv6 还是双限流
                            "family_waits": _ysp_family_waits(),
                            "plays": len(relay_stats["cached"]),
                            # 三台同看时用来看「是不是同一条流」：在播几条、每分钟
                            # 打了几次上游分片。一条流约 15 次/分。
                            "active_streams": relay_stats.get("active_streams", 0),
                            "up_per_min": relay_stats.get("up_per_min", 0),
                            "errors": list(relay_stats["errors"].values())[:3],
                            "dns_errors": list(relay_stats.get("dns_errors", {}).values())[:3],
                            # 最近一次失败的时间/原因：面板据此判断是「正在失败」
                            # 还是「历史累计、已经恢复」，不再把累计数当现状。
                            "last_failure_ago": relay_stats.get("last_failure_ago"),
                            "last_failure": relay_stats.get("last_failure", ""),
                            "last_dns_failure_ago": relay_stats.get("last_dns_failure_ago"),
                            "last_dns_failure": relay_stats.get("last_dns_failure", ""),
                            "segments": relay_stats["segments"],
                        },
                        "endpoints": {
                            "m3u": f"{pre}/playlist.m3u",
                            "txt": f"{pre}/txt",
                            "json": f"{pre}/json",
                            "epg": f"{pre}/epg.xml",
                            "logo": f"{pre}/logo/<频道名>.png",
                            "live": f"{pre}/live/<slug>.m3u8",
                            "live_list": f"{pre}/api/live",
                            "relay": f"{pre}/relay/<slug>/p/<token>",
                            "settings": f"{pre}/api/settings",
                            "hidden": f"{pre}/api/hidden",
                            "version": f"{pre}/api/version?check=1",
                        },
                    }
                )
            elif path == "/api/settings":
                self._json({"settings": state.current_settings(load_result(settings) or {}), "epg": state.epg.stats()})
            elif path == "/api/custom_sources":
                from . import custom as custom_store

                items = custom_store.load(settings)
                self._json({
                    "sources": [x.to_dict() for x in items],
                    "modes": [{"value": k, "label": v} for k, v in custom_store.MODE_LABELS.items()],
                    "path": str(custom_store.store_path(settings)),
                    "max": custom_store.MAX_SOURCES,
                })
            elif path == "/api/region/options":
                from .region import ISP_NAMES, PROVINCES

                self._json({
                    "provinces": [{"code": k, "name": v} for k, v in PROVINCES.items()],
                    "isps": [{"code": k, "name": v} for k, v in ISP_NAMES.items()],
                })
            elif path == "/api/channels":
                result = load_result(settings) or {}
                hidden = set(settings.hidden)
                disabled = _module_disabled_names(settings)
                custom_enabled = _enabled_custom_names(settings)
                rows = []
                for row in (result.get("channels", []) or []):
                    # 与订阅一致：关掉的模块整组不返回，面板只显示启用的源
                    if not _row_module_visible(row, disabled):
                        continue
                    if not _row_kids_visible(row, settings):
                        continue
                    # 停用/已删除的自定义源立即消失，不用等下一轮重采
                    row = _row_custom_visible(row, custom_enabled)
                    if row is None:
                        continue
                    rows.append(dict(row, hidden=row.get("name") in hidden))
                self._json({
                    "generated_at": result.get("generated_at", ""),
                    "channels": rows,
                    "hidden": sorted(hidden),
                })
            elif path == "/health":
                self._json({"ok": True, "running": state.running})
            elif path == "/api/version":
                from .updater import check

                force = "1" in parse_qs(urlsplit(self.path).query).get("check", [])
                self._json(check(__version__, force=force))
            elif path == "/api/relay":
                self._json(state.relay.stats())
            elif path.startswith("/relay/"):
                self._relay(path)
            elif path.startswith(("/live/", "/ysp/")) and path.endswith(".m3u8"):
                slug = path.rsplit("/", 1)[-1][: -len(".m3u8")]
                self._live(slug)
            elif path == "/api/live":
                from . import ysp

                # 先列「当前这份结果里真在用的地址」——官方源接进来之后，央视
                # 走的是 /live/o:... 这类静态 slug，只列央视频那张表等于给了
                # 一堆已经不是首选的地址，复制过去当然对不上号。
                rows: list[dict] = []
                names: set[str] = set()
                result = load_result(settings) or {}
                for row in result.get("channels", []) or []:
                    name = str(row.get("name") or "")
                    best = next((s for s in (row.get("streams") or []) if s.get("slug")), None)
                    if not name or not best:
                        continue
                    slug = str(best["slug"])
                    rows.append({
                        "slug": slug, "name": name, "source": "当前列表",
                        "url": f"/live/{slug}.m3u8",
                    })
                    names.add(name)
                for row in ysp.CHANNELS:
                    slug, name = row[0], row[1]
                    if name in names:
                        continue
                    rows.append({"slug": slug, "name": name, "source": "央视频",
                                 "url": f"/live/{slug}.m3u8"})
                self._json({
                    "hint": "把 /live/<slug>.m3u8 填进播放器，由本机转发，任何播放器都能放",
                    "channels": rows,
                })
            else:
                self._json({"error": "not found", "path": path}, 404)

        def do_HEAD(self) -> None:  # noqa: N802
            """HEAD 探活本地应答，绝不为它换票或取清单。

            播放器（以及面板里的「检测可用性」）会用 HEAD 把每个台问一遍，
            一台一张票正好撞上按出口 IP 的频率限制。HEAD 只需要状态码和头，
            本地回 200 空体即可；真正要看的 GET 才走上游。
            """
            path = self._require()
            if path is None:
                return
            if path.startswith(("/live/", "/ysp/")) and path.endswith(".m3u8"):
                slug = path.rsplit("/", 1)[-1][: -len(".m3u8")]
                if live_target(slug) is not None:
                    self._send(200, b"", "application/vnd.apple.mpegurl; charset=utf-8",
                               cache="no-store")
                    return
            self.do_GET()

        def _body(self) -> dict | None:
            """读 JSON 请求体；不合法时已经回过 400，返回 None。"""
            try:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(min(length, 64 * 1024)) if length else b"{}"
                values = json.loads(raw.decode("utf-8") or "{}")
            except (ValueError, UnicodeDecodeError) as exc:
                self._json({"error": f"请求体不是合法 JSON：{exc}"}, 400)
                return None
            if not isinstance(values, dict):
                self._json({"error": "需要一个 JSON 对象"}, 400)
                return None
            return values

        def do_POST(self) -> None:  # noqa: N802
            path = self._require()
            if path is None:
                return
            if path == "/api/update":
                # 可选 body：{"module": "湖北移动源"} 只重采这一个模块（旧名也认）。
                # 顶栏全量按钮和老客户端 POST 空 body，都按全量处理。
                values = self._body()
                module = str((values or {}).get("module") or "").strip()
                started = state.trigger(module)
                if started:
                    message = f"已开始只更新「{module}」" if module else "已开始更新"
                    active = module
                else:
                    active = state.update_module if state.running else ""
                    message = (
                        f"已有任务正在更新「{active}」，等它完成后再试"
                        if active else "已有任务在执行"
                    )
                self._json({"started": started, "message": message, "module": module,
                            "active_module": active})
            elif path == "/api/settings":
                values = self._body()
                if values is None:
                    return
                try:
                    updated = state.apply_settings(values)
                except ValueError as exc:
                    # 典型就是密码带了空格、斜杠、中文——回 400 说清楚，
                    # 别静默改成别的字符串让人下次进不去
                    self._json({"error": str(exc)}, 400)
                    return
                # 密码不进日志：面板日志会显示在页面上，也可能被人截图发出去。
                # 只记这次提交的那几项——以前拿整份设置（含 modules/hidden）去记，
                # 每次保存都会往面板日志里塞一条几十 KB 的长行。
                def _short(v) -> str:
                    text = str(v)
                    return text if len(text) <= 160 else text[:157] + "..."

                shown = {
                    k: ("***" if k in ("secret", "migu_token", "migu_user_id") and v else _short(v))
                    for k, v in (values or {}).items()
                }
                state.log(f"[设置] 已更新 {', '.join(f'{k}={v}' for k, v in shown.items())}")
                # 飞牛台标开关打开时立刻开始验证公网直链，别等下一次拉订阅——
                # 否则用户勾完开关看到的订阅还是全部回退本机地址，会以为没生效。
                # 已验证过的台会被跳过，重复触发没有代价。只在这次确实提交了
                # fly_logo 时才做，别的页保存不必反复扫一遍。
                if settings.fly_logo and "fly_logo" in (values or {}):
                    state.warm_remote_logos()
                self._json({"ok": True, "settings": updated,
                            "remote_logos": state.remote_logos.stats()})
            elif path == "/api/custom_sources":
                values = self._body()
                if values is None:
                    return
                from . import custom as custom_store

                try:
                    items = custom_store.parse_payload(values)
                    custom_store.save(settings, items)
                except ValueError as exc:
                    self._json({"error": str(exc)}, 400)
                    return
                names = "、".join(x.name for x in items) or "（空）"
                state.log(f"[自定义源] 已保存 {len(items)} 条：{names}")
                # 停用/删除要在订阅和面板立刻生效；顺手刷新换台预热的邻居映射
                state._refresh_warm_map()
                self._json({"ok": True, "sources": [x.to_dict() for x in items]})
            elif path == "/api/custom_sources/test":
                values = self._body()
                if values is None:
                    return
                url = str(values.get("url") or "").strip()
                if not url.lower().startswith(("http://", "https://")):
                    self._json({"ok": False, "error": "请填 http:// 或 https:// 开头的地址"}, 400)
                    return
                from . import custom as custom_store
                from .net import HttpClient

                client = HttpClient(
                    user_agent=str(values.get("ua") or "").strip() or settings.user_agent,
                    timeout=8, retries=1, ip_mode="auto",
                )
                result = custom_store.classify(
                    client, url,
                    ua=str(values.get("ua") or "").strip(),
                    mode=str(values.get("mode") or "auto"),
                )
                self._json(result)
            elif path == "/api/region/probe":
                values = self._body()
                if values is None:
                    return
                province = str(values.get("province") or "").strip().lower()
                isp = str(values.get("isp") or "").strip().lower()
                if not province or not isp:
                    self._json({"error": "需要同时提供省份和运营商"}, 400)
                    return
                from .autoregion import _template_match, channel_names_of, clean_list
                from .ispcheck import check as isp_check, fetch_list, list_note, verdict

                # 面板上是「点一下等几秒」，所以样本和超时都压小：
                # 只要看出这省这家有没有公开入口、通不通即可，不做全量探测。
                # 但过滤规则和真正接入完全一致（clean_list + 频道模板 + 80 条上限），
                # 这样结论「能接 N 条 / 覆盖哪些台」与之后点「更新源」的结果对得上。
                text, list_state = fetch_list(province, isp, timeout=6.0)
                match = _template_match(settings)
                filtered = clean_list(text, match=match) if list_state == "ok" else []
                public_rows = clean_list(text, limit=10**6) if list_state == "ok" else []
                channels = channel_names_of(settings, filtered) if filtered else []
                prefer: list[tuple[str, int]] = []
                for _name, url in filtered:
                    try:
                        parts = urlsplit(url)
                        host = parts.hostname or ""
                    except ValueError:
                        continue
                    if host:
                        port = parts.port or (443 if parts.scheme == "https" else 80)
                        prefer.append((host, port))
                result = isp_check(
                    province, isp, timeout=2.0, sample=3,
                    text=text, list_state=list_state, prefer_endpoints=prefer,
                )
                result["clean_entries"] = len(filtered)
                result["clean_channels"] = channels
                result["public_entries"] = len(public_rows)
                result["note"] = list_note(result)
                result["verdict"] = verdict({}, result)
                result["preview"] = {
                    "entries": len(filtered),
                    "channels": channels,
                    "public_entries": len(public_rows),
                }
                self._json(result)
            elif path == "/api/region/scan":
                values = self._body()
                if values is None:
                    return
                province = str(values.get("province") or "").strip().lower()
                if not province:
                    self._json({"error": "缺少省份"}, 400)
                    return
                from .ispcheck import scan_province

                self._json(scan_province(province, timeout=4.0))
            elif path == "/api/hidden":
                values = self._body()
                if values is None:
                    return
                names = values.get("names") or values.get("name") or []
                flag = values.get("hidden", True)
                if isinstance(flag, str):
                    flag = flag.strip().lower() not in ("", "0", "false", "no", "off")
                updated = state.set_hidden(names if isinstance(names, list) else [names], bool(flag))
                state.log(
                    f"[隐藏] {'隐藏' if flag else '恢复'} {', '.join(names if isinstance(names, list) else [names])}"
                    f"，当前隐藏 {len(updated)} 个台"
                )
                self._json({"ok": True, "hidden": updated})
            else:
                self._json({"error": "not found"}, 404)

    return Handler


def _due_tasks(
    settings, now: datetime, mono: float, last_full: float, done: dict[str, str],
) -> list[tuple[str, str]]:
    """这一拍到点的定时任务，返回 ``[(task, slot)]``。

    task：``full`` = 全局全量（央视频开了独立时刻时跳过它）；``ysp`` = 央视频独立
    时刻更新；``measure`` = 真实抽测定时。``done`` 记各任务已执行的槽位
    ``"YYYY-MM-DD HH:MM"``，同一时刻只跑一次；上一条更新还在跑时不写 done，
    下一拍（15 秒后）重试——2 分钟窗口内补跑，不会因为恰好撞上全量更新就丢掉。
    """
    date = now.strftime("%Y-%m-%d")
    tasks: list[tuple[str, str]] = []
    interval = settings.interval_hours
    if interval > 0 and mono - last_full >= interval * 3600:
        tasks.append(("full", f"{date} {now.hour:02d}"))
    # 央视频模块被面板关掉时，独立更新和抽测都不必按点跑（跑了也没源可采）
    ysp_on = not settings.module_disabled("央视频")
    now_min = now.hour * 60 + now.minute
    if ysp_on:
        # 抽测只在「还有定时更新在跑」时才有意义：全局自动更新关掉、央视频也不独立时不单独拉起
        can_measure = interval > 0 or settings.ysp_independent
        pairs: list[tuple[str, list[str]]] = [("ysp", settings.ysp_times)]
        if can_measure:
            pairs.append(("measure", settings.measure_times))
        for kind, times in pairs:
            for t in times:
                try:
                    hh, mm = t.split(":")
                    due_min = int(hh) * 60 + int(mm)
                except (ValueError, AttributeError):
                    continue
                # 2 分钟窗口（取模照顾跨零点）：到点后最多晚 2 分钟补跑
                if (now_min - due_min) % (24 * 60) >= 2:
                    continue
                slot = f"{date} {t}"
                if done.get(kind) != slot:
                    tasks.append((kind, slot))
                    break
    return tasks


def _scheduler(state: State) -> None:
    """定时更新：全局间隔 + 央视频独立整点 + 抽测整点，每一拍都重新读设置。"""
    # 启动后第一拍就视为全量到期（和旧版一致：服务起来先跑一轮）。serve() 里
    # run_on_start 已经在跑时 trigger 返回 False，不会并发叠加。
    last_full = time.monotonic() - max(0.0, state.settings.interval_hours) * 3600
    while True:
        time.sleep(15)
        settings = state.settings
        now = datetime.now()
        mono = time.monotonic()
        for task, slot in _due_tasks(settings, now, mono, last_full, state.sched_done):
            if task == "full":
                # 央视频开了独立整点：全量更新不再重采它（沿用上一轮），
                # 免得白天的全量把央视频又打一轮请求
                skip = ("央视频",) if settings.ysp_independent else ()
                if state.trigger(skip_modules=skip, source="全量定时更新"):
                    last_full = mono
                    state.sched_done["full"] = slot
                    # 宽带识别缓存一天就过期，容器长期不重启时每轮顺手刷一次
                    state.refresh_region()
            elif task == "ysp":
                if state.trigger("央视频", source=f"央视频独立时段 {slot.split(' ')[-1]}"):
                    state.sched_done["ysp"] = slot
            elif task == "measure":
                if state.trigger(
                    "央视频", measure=True, source=f"央视频抽测时段 {slot.split(' ')[-1]}",
                ):
                    state.sched_done["measure"] = slot


class Server(ThreadingHTTPServer):
    """并发播放要留够线程与排队位。

    一个频道同时有子清单、若干分片、密钥在跑，多开几个台就上两位数连接。
    默认 backlog 只有 5，播放器会开始报「连接被拒绝」。
    """

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128


def serve(settings: Settings, host: str = "0.0.0.0", port: int = 9797) -> None:
    state = State(settings)
    report = load_result(settings).get("report", {})
    if report:
        state.report = report
        state.last_finished = report.get("finished_at", "")

    if settings.run_on_start:
        state.trigger()
    else:
        # 升级前的结果里没有少儿分组，但少儿默认开。后台单独抓一轮，
        # 用户更新镜像后不用等下一个定时全量周期，订阅里就能看到少儿。
        from .kids import KIDS_MODULE

        old = load_result(settings) or {}
        if settings.kids_enabled and not any(
            display_module(str(c.get("group") or "")) == KIDS_MODULE
            for c in (old.get("channels") or [])
        ):
            state.trigger(KIDS_MODULE)

    threading.Thread(target=_scheduler, args=(state,), daemon=True).start()
    # 识别宽带放后台：面板第一屏就能打开，几秒后那一行自己补上
    threading.Thread(target=state.refresh_region, daemon=True).start()
    interval = settings.interval_hours
    state.log(
        f"定时更新：每 {interval:g} 小时一次" if interval > 0 else "定时更新：已关闭（面板里可以打开）"
    )
    if settings.ysp_times:
        state.log(
            "央视频独立更新：每天 " + "、".join(settings.ysp_times)
            + "（全量定时更新不再重采央视频）"
        )
    m_times = settings.measure_times
    state.log(
        "抽测时间：每天 " + "、".join(m_times) + "（真实测速，只影响央视频）"
        if m_times
        else "抽测时间：已关闭（央视频码率/测速沿用上次缓存）"
    )

    httpd = Server((host, port), make_handler(state))
    state.log(
        f"服务已启动：http://{host}:{port}{secret_prefix(settings.secret) or '/'}"
        f"  （订阅地址 {secret_prefix(settings.secret)}/playlist.m3u）"
    )
    if settings.secret:
        state.log("已开启访问密码：所有地址都要带 /<密码>/ 这一段，不带会回「身份认证失败」")
    state.log(
        f"分片缓存上限 {int(settings.relay_cache_mb)} MB，清单预取 {settings.playlist_ttl:g} 秒一次，"
        "多客户端共用一个上游连接池"
    )
    if not settings.public_url:
        state.log("提示：未设置对外地址，列表按请求的 Host 现拼；套了反代会自动用外网域名")
    # 画质上限被环境变量压住时给一句明说：配置文件里改对了也不生效，
    # 而这一项直接决定「4K 官方源要不要」，卡在 1080 就是卫视退回空壳源。
    if os.environ.get("HDIPTV_MAX_HEIGHT") and settings.max_height <= 1080:
        state.log(
            f"注意：环境变量 HDIPTV_MAX_HEIGHT={settings.max_height} 把画质上限压住了，"
            "只有 4K 一路的官方源（芒果、浙江广电）会被整条丢掉；"
            "不需要就删掉这条环境变量，或改成 2160"
        )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        state.log("收到退出信号")
    finally:
        httpd.server_close()


__all__ = ["serve", "State", "make_handler"]
