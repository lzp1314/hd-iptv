"""播放清单改写：由本机用正确的请求头取清单，分片交给播放器直连。

有些 CDN 只放行自家客户端的 User-Agent。HTTP 的 m3u 语法里虽然有
``#EXTVLCOPT:http-user-agent=``，但播放器请求 HLS 的子清单和分片时会换成
自己的 UA，于是主清单能打开、画面却出不来——表现就是"列表里只有一个台能播"。

**所以清单必须由本机取**（用上游认的 UA）。但**分片一定要让播放器直连 CDN**，
不能经本机转发——这是实测出来的关键差别：同一条流，全部经本机代理时，本机去
拉分片会被平台回 403（每片一次裸请求，被判成异常流量），而只在清单这一跳经本机、
分片直连时，任何播放器都能稳定播。区别只在于「谁去拉分片」：播放器连着 TLS
会话、带 keep-alive，本机代理则是几百个孤立的短连接。

默认因此是 ``direct`` 模式：改写清单里的每一行成**上游绝对地址**，播放器直连。
少数播放器（或 CDN 对来源 IP 挑剔时）需要旧的全代理行为，把模式切成 ``proxy``
即可——那时的分片才会走 ``/relay/...``。

**为什么播放器会「看十几秒就跳到下一个台」**：播放器把列表里的每一条当成一段
媒体，某一条一旦取不到（4xx/5xx、超时），它就顺延播下一条——于是失败一次等于
跳一个台。上游对同一 IP 的请求频率很敏感，播放器刷新清单加上多客户端同时看，
很容易撞上拒绝。所以这里的策略是「宁可慢一点、也别让播放器看到失败」：

- 清单正文**每次现取**，不做跨刷新复用；只有同一瞬间的并发合并成一次上游请求
- 清单拉取失败时**返回上一份成功的清单**（最多 120 秒），播放器不会跳台
- 清单「冻住」会被发现并换票重取：同一个 ``#EXT-X-MEDIA-SEQUENCE`` 超过 10 秒
  没往前滚，就不是「刚好没滚」，而是那张带 token 的地址卡住了——这类卡死不报
  错，播放器播完手里的十几秒就定在那儿，只能靠比对序号抓出来
- 分片按内容缓存（同一片不会变），重复请求、拖动、多客户端都不再打上游（仅 proxy 模式）
- 分片被拒时换同一张票的镜像入口重取（不碰清单入口状态），镜像也拒才报错。
  分片失败播放器只会重试这一片，不会跳到下一个台
- 地址拿到后一直用，只有上游真的拒绝（401/403/404/410）才换新的，且换地址有
  45 秒冷却，避免失败时把接口敲爆

安全：proxy 模式下中转目标只允许上游自己的域名，避免变成一个可以访问任意地址的代理。
"""

from __future__ import annotations

import base64
import http.client
import inspect
import math
import os
import queue
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict, deque

from .net import HttpClient, dns_stats

# 允许中转的域名后缀。只放行上游自己的 CDN，不做通用代理。
# miguvideo.com：咪咕最终节点的清单不带 CORS 头、且是 http，浏览器面板直连
# 会被拦，必须让子清单/分片经本机转发（同源下发）。只放行这个域名及其子域。
ALLOW_SUFFIX = (".cctv.cn", ".cctv.com", ".ysp.cctv.cn", ".cztv.com", ".cztvcloud.com",
                ".chinamobile.com", ".miguvideo.com")

# 运营商 IPTV 直播边缘的 IPv6 段（移动 2409 / 联通 2408 / 电信 240e）。这类地址
# 只能按 IP 放行：302 之后上游给的就是裸 IPv6，没有任何域名可以拿去比后缀。
_CARRIER_V6 = ("2409", "2408", "240e")

# m3u8 里的 URI 属性（#EXT-X-KEY / #EXT-X-MAP / #EXT-X-MEDIA 等）
_URI_ATTR = re.compile(r'URI="([^"]+)"')

# 清单滚到第几片了。同一个地址反复取却一直是这个数，就说明清单冻住了
_SEQ_LINE = re.compile(r"#EXT-X-MEDIA-SEQUENCE:\s*(\d+)")

# 视为「地址已失效」的状态码。
# 417（Expectation Failed）也算：央视频的 mobilelive 节点对同一个清单地址
# 请求几次之后就回 417，换个入口或换票立刻恢复（2026-11-27 实测）。以前它
# 不在表里，落到「非 200」分支只做几秒退避，不换入口——只能等退避完再撞同一个
# 坏地址，CCTV-6 因此反复断流。
_GONE = (401, 403, 404, 410, 417)

# 真的「本机出口被上游拒绝」。417 不在此列：它是签名/请求层面的拒绝，换个入口
# 就能过，不该当成出口限流去整台冷却 30 秒。
_FORBIDDEN = (401, 403, 410)

# 分片被拒时，重试前的等待
_RETRY_PAUSE = 0.25

# 取清单/分片时带的 Referer
_REFERER = "https://live.cctv.cn/"

# 直连时可以把分片从 https 降成 http 的域名。
#
# 实测（2026-11-25，NAS 出口）：央视频 CDN 的**同一个分片地址**，https 与 http
# 返回完全相同的字节（2072324 字节，逐字节一致），http 不会被 302 回 https。
#
# 为什么要降：电视盒子（观屿、各类 libVLC 外壳）的 TLS 栈普遍很旧——根证书链
# 不全、只支持到 TLS 1.0/1.1、断电重启后系统时间是错的——播放器直连 https 分片
# 一律报「网络连接错误」。而同一台盒子播 http 的咪咕、运营商源完全正常，说明
# 盒子本身能跑 http。降级之后盒子不必做 TLS 握手，分片仍是它自己直连 CDN，
# 不经过 NAS，因此不会把本机出口打成高频请求（转发正是因此被平台回 403）。
_PLAIN_SUFFIX = (".ysp.cctv.cn",)

# 央视频的票据与入口寿命。**2026-11-26 只取一次票、每 5 秒拉一次清单 + 真下一片，
# 实测（NAS 出口）**：
#
# * 主入口 ``live-dtocnc-cdn``：0~60 秒 13 轮、26 次请求全部 200，第 65 秒分片才
#   开始 403 —— 票据**不是**「用 2 次就废」，之前那个结论是把「入口到期」看成了
#   「票用旧了」；
# * 同一个 token 切到备份入口 ``bklive-dtocnc-cdn``：立刻 200，又续了 50 秒，
#   序号连续（同一套 MEDIA-SEQUENCE），播放器无感；
# * 另一族 ``hlsliveali-cdn`` 更短命，35 秒就废。所以每次重新取票都是在**抽签**
#   落到哪个节点，抽到差的那个 35 秒后就卡。
#
# 也就是说：一张票能撑 110 秒（两个入口各约 60 秒），而接口自报 vkey 有效期 4 小时。
# 以前「用满 2 次就换票」等于每 10 秒打一次 ``play_info``——每分钟 6 张票，而
# ``play_info`` 恰恰是按出口 IP 风控的接口。这既是请求量的真正来源，也解释了为什么
# 一个人看也会被限流：不是人多，是自己换得太勤。
#
# 入口寿命不固定（实测 60/110/258 秒都有），不按固定时间切。入口什么时候坏，
# 只有上游的 403 说得准：被拒就换备用入口（``_rotate_entry``），两个都坏才换票。
# 票本身给一个总寿命上限，防止一张票被无限续用。
_TICKET_TTL = 110.0
# 某个入口刚被 403：这么久之内不再选它。
_ENTRY_COOLDOWN = 60.0
# 某个入口**连不上**（状态码 0，不是被拒）：只歇这么久。
#
# 两者的性质不一样。「403」是上游对这张票/这个出口的判断，熄一分钟是给它时间
# 过去；「连不上」更可能是边缘节点对本机是死的，也可能只是十几秒的网络抖动。
# 拿 60 秒去惩罚一次抖动，代价是把好好的备用入口也一起关掉（2026-11-27 那次
# 换票风暴就是这么起来的）。15 秒够跨过一次抖动，又不会把死节点留在轮转里。
_ENTRY_BLIP = 15.0
# 主、备入口**都**回 403 = 本机出口正在被官方限流。此后这么久一枪不打上游。
#
# 为什么是 30 秒而不是「退避 1 秒再试」：播放器失败后的重试是毫秒级的，我们
# 每试一次就要打两枪（主 + 备），只会把惩罚期一轮轮续着。实测被限后连续 145
# 秒请求全是 403，中间一次没成功——那 145 秒里有 100 多次是我们自己敲出来的。
# 30 秒是 aki 用两天 1487 次 403 日志回放出来的拐点：冷却 5/15/30/60/120 秒
# 分别挡掉 54/59/65/65/66% 的上游请求，30 秒之后再加长几乎不再多挡，
# 只会让官方恢复后观众白等。
_FORBIDDEN_SCHEDULE = (30.0, 60.0, 120.0, 300.0, 600.0)
_FORBIDDEN_COOLDOWN = _FORBIDDEN_SCHEDULE[0]


def _is_ysp_url(url: str) -> bool:
    """这个地址是不是央视频 CDN（票据只能用两三次的那一家）。"""
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return host.endswith(_PLAIN_SUFFIX)


def _mirror_entries(url: str) -> list[str]:
    """同一个 token 的主/备入口，主在前。

    央视频的一次 ``play_info`` 会给两条地址，主机名只差 ``bk`` 前缀、路径完全
    一样（实测 ``live-dtocnc-cdn.ysp.cctv.cn`` ↔ ``bklive-dtocnc-cdn.ysp.cctv.cn``，
    ``hlsliveali-cdn`` 同理）。主入口约 60 秒后开始对分片回 403，备入口立刻就能
    接上，序号还是连续的——等于白捡一倍寿命，不用重新取票。

    只有央视频域名这么推导。别的源主备命名没有规律，硬拼只会多打一枪 404。
    """
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return [url]
    host = (parts.hostname or "").lower()
    if not host.endswith(_PLAIN_SUFFIX):
        return [url]
    if host.startswith("bk"):
        order = [host[2:], host]
    else:
        order = [host, "bk" + host]
    netloc_port = f":{parts.port}" if parts.port else ""
    out: list[str] = []
    for name in order:
        if not name:
            continue
        out.append(
            urllib.parse.urlunsplit(
                (parts.scheme, name + netloc_port, parts.path, parts.query, parts.fragment)
            )
        )
    return out or [url]


def _ipv6_host(url: str) -> str:
    """地址里的主机是 IPv6 字面量就返回它，否则返回空串。"""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return ""
    host = (parts.hostname or "").strip("[]").lower()
    return host if ":" in host else ""


def _carrier_v6(url: str) -> bool:
    """是不是运营商的 IPv6 直播边缘。"""
    host = _ipv6_host(url)
    return bool(host) and host.split(":", 1)[0] in _CARRIER_V6


def allowed(url: str) -> bool:
    """目标地址是否在放行名单内。"""
    if _carrier_v6(url):
        # 运营商 IPTV 边缘只有 IP、没有域名，只能按段放行：限死在 2409/2408/240e，
        # 不然 /relay/<slug>/p/<token> 就成了任意地址都能借道的中转口。
        return True
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    host = (parts.hostname or "").lower()
    if not host:
        return False
    for suffix in ALLOW_SUFFIX:
        bare = suffix.lstrip(".")
        if host == bare or host.endswith(suffix):
            return True
    return False


def encode(url: str) -> str:
    """把目标地址编成 URL 安全的一段。"""
    raw = base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii")
    return raw.rstrip("=")


def decode(token: str) -> str:
    """还原目标地址，非法输入返回空串。"""
    pad = "=" * (-len(token) % 4)
    try:
        return base64.urlsafe_b64decode(token + pad).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return ""


# 静态源的 slug 前缀：``o:`` + base64url(上游地址)。
#
# 为什么把地址编进 slug 而不是维护一张「slug → 地址」的注册表：中转层的一切
# （分片窗口、预取节奏、失效清退）都按 slug 记账，注册表就得跟着结果文件一起
# 重建，进程重启或换一份结果就可能对不上。编进 slug 之后，一个 slug 自带全部
# 信息，重启、重跑、多进程都一致。地址本身是固定的（运营商源不换票），所以
# slug 也固定，窗口能跨更新复用。
#
# 需要这层的只有「上游落在 IPv6 上」的源：官方 IPTV 边缘只发 IPv6 单播，而
# 播放器多半没有 IPv6；让清单和分片都从本机过一手，播放端就与 IPv6 无关了。
STATIC_PREFIX = "o:"

# 普通上游源（聚合源、公开转播）也走中转，用 ``u:`` 区分。
#
# 为什么不能只让「官方源 / IPv6 源」走中转，其余直连：直连的地址是**采集那一刻**
# 从上游拿到的，写进订阅之后就不再变。而聚合源普遍认 UA、按 IP 限流、地址里还
# 带 ``time=`` 这类时间戳——播放器（尤其 ExoPlayer 系）拿到的是一个它自己拼不出来
# 的请求，撞上校验就回 403，表现就是「列表能刷出来，点进去源服务器返回错误」。
# 列表里的 ``#EXTVLCOPT:http-user-agent`` 只有 VLC 认，ExoPlayer 直接当注释跳过。
#
# 改成本机取清单之后，用的是采集阶段就验证过的那套请求头，播放器只需取分片
# （分片绝大多数不校验 UA），「能刷出列表却播不了」这一类就没了。
RELAY_PREFIX = "u:"

# 这类源要的 UA（实测移动的 IPTV 边缘认 okhttp，浏览器 UA 也放行，但用
# 机顶盒同款更稳）
_STATIC_UA = "okhttp/3.12.0"


def needs_relay(url: str) -> bool:
    """这个上游地址是否必须由本机转发（落在 IPv6 上）。"""
    return bool(_ipv6_host(url))


def static_ua() -> str:
    """取官方静态源该用的 UA。

    调用方自己解析线路时（频道级 slug 要按线路决定走哪条）得知道这个值，
    不然会拿浏览器 UA 去打只认机顶盒的运营商边缘。
    """
    return _STATIC_UA


def static_slug(url: str) -> str:
    """为官方源生成 slug（运营商边缘，走机顶盒 UA）。"""
    return STATIC_PREFIX + encode(url)


def plain_slug(url: str) -> str:
    """为普通上游源生成 slug（聚合源等，走采集时的浏览器 UA）。"""
    return RELAY_PREFIX + encode(url)


def static_url(slug: str) -> str:
    """从静态 slug 还原上游地址；``o:`` 与 ``u:`` 两种前缀都认。

    两者只差「取清单时用哪套请求头」，对调用方来说都是「地址编在 slug 里，
    不用注册表」。
    """
    for prefix in (STATIC_PREFIX, RELAY_PREFIX):
        if slug.startswith(prefix):
            return decode(slug[len(prefix):])
    return ""


def slug_ua(slug: str) -> str:
    """这条静态 slug 该用哪套 UA。``u:`` 用浏览器 UA，其余用机顶盒 UA。"""
    if slug.startswith(RELAY_PREFIX):
        from .settings import BROWSER_UA

        return BROWSER_UA
    return _STATIC_UA


# 频道级 slug：``c:`` + base64url(频道名)。
#
# 和静态 slug 的区别在「一个 slug 对应几条线路」。静态 slug 自带一条上游地址，
# 出一条、换一条都得重写列表；而列表里每个台只写一行，那条一旦被上游拒了，
# 播放器就直接报「无法播放」——它手里没有任何备份。
#
# 频道级 slug 只记「是哪个台」，具体用哪条线路交给中转层现场决定：清单取不到
# 就换下一路，播放器这边看到的永远是同一个地址，不需要重新拉订阅。等于把
# 「这个台有好几条源」这件事从列表里挪到了服务端。
CHANNEL_PREFIX = "c:"
# 模块名与频道名的分隔符。选控制字符是因为它不可能出现在配置里的频道名中，
# 也不需要转义；旧 slug 没有这个字符，解析时按「整个都是频道名」兼容。
_MODULE_SEP = "\x1f"


def channel_slug(name: str, module: str = "") -> str:
    """为频道生成频道级 slug。

    ``module`` 是源条目的名字（如「咪咕视频」「运营商官方源」）。同一个台在
    不同模块里各自成组，必须各自用一个地址——否则两条线共用一个 ``c:``
    地址，用户在某个分组里点播却换到了另一个模块的线路，模块隔离就破了。
    """
    key = f"{module}{_MODULE_SEP}{name}" if module else name
    return CHANNEL_PREFIX + encode(key)


def channel_name(slug: str) -> str:
    """从频道级 slug 还原频道名；不是频道级 slug 返回空串。

    带模块前缀的新 slug 只返回频道名部分，模块信息仍完整保留在 ``slug`` 本身
    （线路表按完整 slug 建索引），这里剥掉只是给日志和展示用。
    """
    if not slug.startswith(CHANNEL_PREFIX):
        return ""
    raw = decode(slug[len(CHANNEL_PREFIX):])
    return raw.split(_MODULE_SEP, 1)[-1] if _MODULE_SEP in raw else raw



def parse_range(spec: str, size: int) -> tuple[int, int] | None:
    """解析 ``bytes=start-end``。不支持/非法返回 None（按整段返回）。"""
    if not spec or not spec.lower().startswith("bytes=") or "," in spec:
        return None
    body = spec.split("=", 1)[1].strip()
    start_s, _, end_s = body.partition("-")
    try:
        if start_s == "":
            # bytes=-N：最后 N 字节
            length = int(end_s)
            if length <= 0:
                return None
            start = max(0, size - length)
            return start, size - 1
        start = int(start_s)
        end = int(end_s) if end_s else size - 1
    except ValueError:
        return None
    if start >= size or start < 0:
        return None
    return start, min(end, size - 1)


class RelayError(Exception):
    """中转失败：上游不可达、被拒、或目标不在放行名单内。"""


class _SegmentCache:
    """按字节数限额的 LRU。分片内容不会变，缓存是安全的。"""

    def __init__(self, max_bytes: int, ttl: float) -> None:
        self.max_bytes = max(0, max_bytes)
        self.ttl = ttl
        self._data: OrderedDict[str, tuple[float, str, bytes]] = OrderedDict()
        self._bytes = 0
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, key: str) -> tuple[str, bytes] | None:
        if self.max_bytes <= 0:
            return None
        now = time.time()
        with self._lock:
            hit = self._data.get(key)
            if hit is None:
                self.misses += 1
                return None
            at, ctype, body = hit
            if now - at > self.ttl:
                self._drop(key)
                self.misses += 1
                return None
            self._data.move_to_end(key)
            self.hits += 1
            return ctype, body

    def peek(self, key: str) -> bool:
        """只看有没有、不算命中也不算未命中。

        预取线程用它判断「这片是不是已经有了」，不能污染面板上的命中率。
        """
        if self.max_bytes <= 0:
            return False
        with self._lock:
            hit = self._data.get(key)
            if hit is None:
                return False
            return time.time() - hit[0] <= self.ttl

    def put(self, key: str, ctype: str, body: bytes) -> None:
        if self.max_bytes <= 0 or not body or len(body) > self.max_bytes:
            return
        with self._lock:
            if key in self._data:
                self._drop(key)
            self._data[key] = (time.time(), ctype, body)
            self._bytes += len(body)
            while self._bytes > self.max_bytes and self._data:
                self._drop(next(iter(self._data)))

    def _drop(self, key: str) -> None:
        item = self._data.pop(key, None)
        if item:
            self._bytes -= len(item[2])

    def resize(self, max_bytes: int) -> None:
        """改限额，并把超出部分从最旧的开始丢掉。"""
        with self._lock:
            self.max_bytes = max(0, int(max_bytes))
            while self._bytes > self.max_bytes and self._data:
                self._drop(next(iter(self._data)))

    def stats(self) -> dict:
        with self._lock:
            return {"entries": len(self._data), "bytes": self._bytes}


# ---------------- 分片滑动窗口 ----------------
# 上游媒体清单只列最近 3 个分片（约 16 秒），但**能取到的不止 3 片**：清单头的
#   #EXT-QQHLS-SEGMENT_RANGE:1786524272-1786524282
# 说明 CDN 上现存的序号范围是 11 片、约 55 秒，再往前的早就回收了。
#
# 以前这里攒到 18 片（90 秒），首片必然落在留存范围之外——播放器一旦从那儿续播
# 就是一片接一片的 403/404，表现是「播一两分钟卡住、然后跳回去」。攒窗口本身没错，
# 错在攒的比上游留得还久。压到 6 片（约 30 秒）刚好盖住播放器起步要的缓冲
# （hls.js 默认 maxBufferLength 30 秒），又稳稳落在 11 片留存之内。
_WINDOW_SEGMENTS = 9       # 最多保留几片。上游 CDN 实测留存 11 片（约 55 秒），
                           # 9 片（约 45 秒）仍留 2 片安全边际。
                           # 为什么不是原来的 6 片：ExoPlayer 的直播起播点默认落后
                           # 3 个 target duration（一片 5~8 秒 → 落后 15~24 秒），
                           # 6 片窗口只剩 6 秒余量，清单断档十几秒就吃干净，画面
                           # 卡死不恢复。9 片把余量抬到 20 秒上下。
# 断流恢复后最多把几个缺口片接回窗口。上限 10 片（约 50 秒）：实测被限流
# 30 秒冷却后会跳 8~10 片，正好覆盖。再多说明断得太久，接回来只会让播放器
# 落后直播一大截，不如让它跳过去。真正的护栏是 _segment_range：CDN 上已经
# 回收的片不会被编造出来。
_BRIDGE_MAX = 10
_FRESH_AGE = 6.0           # 窗口超过这么久没更新，就不再当它是新鲜的（会去上游要一份新的）
                           # 实际取值 = max(这个, 预取间隔 + 2)，见 _fresh_age
_STALE_MAX = 45.0          # 再旧也还能发给播放器：上游一时取不到时先顶着，别让画面断。
                           # 与窗口总时长对齐（9 片约 45 秒）——顶住的这份本身就是
                           # 45 秒内容，给超过它的年龄没有意义。
_PREFETCH_EVERY = 5.0      # 有人在看时，后台每隔这么久替播放器去要一次清单
                           # 上游 5 秒滚一片，取更勤有一半是「同一份清单」的无效请求，
                           # 白白烧出口配额，反过来把自己打成限流
_ACTIVE_FOR = 15.0         # 这么久没人要清单就认为没人看，停止预取
_FROZEN_AFTER = 10.0       # 分片序号这么久没往前滚，判定上游冻住

# —— 按序号主动追片 ——
#
# CCTV-6 这类台的结构短板：一片只有 3 秒、清单只列 3 片，一共 **9 秒**内容
# （CCTV-1 是 3×5=15 秒）。而「同一个清单地址连取 2~5 次就开始 403」，于是
# 每 5 秒刷一次清单、每十几秒换一次入口、每分钟换好几张票——403 计数被我们
# 自己顶起来，面板上看着像「上游一直在拒绝」，其实全是刷清单刷出来的。
#
# 2026-12-01 实测（本机直连央视频 CDN，CCTV-6 / CCTV-1 / CCTV-8 都验过）：
# 同一张票下把文件名里的序号加一，等一片的时长再去取，**200**；连续追 21 片
# （约 63 秒）全部 200，``svrtime`` 换成当前时间也能取。也就是说序号是单调、
# 可预测的——根本不用等上游把新清单摆出来。
#
# 所以这里加一条路：窗口里有新片就按序号把下一片追回来，直接接到窗口尾部。
# 播放器看到的是清单自己在往前滚，而**清单刷新可以从 5 秒一次退到一分钟一次
# （只为续票）**——换票频率掉一个数量级，403 也跟着掉。
#
# 三条自律：
# * 只在分片真的经本机转发时追（direct 模式下播放器直连 CDN，追回来没人用，
#   纯属白烧出口带宽）；
# * 追不到（403/404，说明那片 CDN 上还没生成）就**安静停下**，不重试、不记失败
#   ——连续几次都追不到就冷却一分钟，回落到原来的清单刷新；
# * 追片用的请求**只打一发**：不走镜像入口、不走重试。投机取巧的事不值得为它
#   多打两个请求。
_CHASE_REFRESH = 90.0   # 这么久没真正并进上游清单，就顺手排一次续票。
                        # 2026-12-16 实测：出口配额是令牌桶，容量约 30 次、回血
                        # 约 66 次/小时；打空后惩罚期 60~75 分钟。45 秒续一次是
                        # 80 次/小时，入不敷出（现场连续看 42 分钟被限）；90 秒
                        # 是 40 次/小时，低于回血，单地址可以一直看下去。
                        # 票约 110 秒过期，90 秒续剩 20 秒余量。
_CHASE_STOP = 130.0     # 追片的硬停线：这么久没续上票才交还控制权。
                        # 必须大于 _CHASE_REFRESH（否则续票失败会立刻停追），
                        # 也要大于票的 110 秒寿命，给续票失败留一点回旋。
                        #
                        # 以前硬停线就是 _CHASE_REFRESH（45 秒），实测有互锁：
                        # 续票那一枪失败 → _next_try 退避 → 窗口 at 不更新 →
                        # 超过 _STALE_MAX 判「死透」→ 退避升到 30 秒 →
                        # 追片仍不接管（fed_at 没变）→ 整个台停摆最长 36 秒，
                        # 而窗口只有 9 片 27 秒，必卡。2026-12-05 4 分钟实测抓到。
_CHASE_RENEW_GAP = 10.0 # 两次续票尝试之间至少隔这么久，别每秒都排一次
_CHASE_MISS_MAX = 3     # 连续追不到几次就先停手
_CHASE_COOLDOWN = 60.0  # 停手多久再试（404 这种「那片还没生成」用这一档）
# 被上游**拒绝**（403/417）跟「片还没生成」（404）不是一回事，不能用同一档。
#
# 2026-12-06 现场：上游对同一出口短时连拒时，追片还在拿同一张死票往前顶，
# 连丢三片（约 9 秒）才交还控制权；交还之后 ``_sweep`` 拿到的还是这张票
# （票龄没过 ``_TICKET_TTL``），刷一次拒一次，窗口就在这一来一回里饿死。
# 所以拒绝要单独算：连拒两次就交还，并且**把这张票作废**，下一次一定换新的。
_CHASE_REJECT_MAX = 2   # 被拒连丢两次就交还，不等三片
_CHASE_RESUME = 12.0    # 因「被拒」交还时的冷却；新票并进来那一刻立即解除
_REJECT = (401, 403, 410, 417)   # 真的被上游拒；404 不算（片还没生成）
_SEG_REJECT_MAX = 2     # 玩家侧分片连拒几次就认定这张票死了
_FORCE_TICKET_GAP = 20.0  # 两次「主动作废票据」之间至少隔这么久
# 一次调度里最多连追几片。后台节拍是 1 秒、而一片只有 3 秒：只追一片的话
# 每次都晚半秒，落后会**一片片累积**（实测 149 秒只推进 39 片，理论 50 片）。
# 这里按「绝对时刻表」排期，落后了就一口气补几片，误差不再累积。
_CHASE_BURST = 3

# —— 换台预热 ——
# 换到一个「没人看过」的台，第一份清单要现换票再取，两个串行往返约 0.3~0.6 秒，
# 叠加播放器连本机、取首片、解码器初始化，就是换台那 1 秒的来源。这里让中转层
# 提前替「下一个台」把票据和清单取回来，换过去时第一份清单直接命中缓存。
#
# 三条自律（缺一条就会把限流做大）：
# * 必须稳定播够 _WARM_DELAY 才预热——连点换台时每个台都进不了「在看」状态，
#   自然不会预热，而那正是最容易把出口打进限流的时刻；
# * 出口余量不足 _WARM_MIN_TOKENS 直接放弃，不能为了下一个台挤掉在播台的刷新；
# * 预热的清单只在 _WARM_VALID 内有效，过期即弃，不做续期（续期等于全天候盯着
#   两个台刷新，成本翻倍）。
_WARM_DELAY = 8.0
_WARM_VALID = 45.0
_WARM_MIN_GAP = 20.0
_WARM_MIN_TOKENS = 5.0

# 「真的有播放器在看」的判定：同一台两次请求的间隔落在 (MIN, WINDOW] 之间才算。
# 播放器拿到清单后要隔两三秒才会再来（hls.js 按分片时长、libVLC 约 5 秒）；
# 而「刷新预览图 / 检测可用性 / 失败自动换台」式的扫台每台只碰一次，或者毫秒级
# 连打两次——都够不到这个区间。只有判定在播的台才值得后台去刷新，否则扫一遍
# 二十个台就是二十次换票加二十次取清单，直接把出口敲进限流。
_PLAYING_MIN_GAP = 1.0
_PLAYING_WINDOW = 15.0

# 403 之后的重试节奏（秒）：先静默一下、换张新票再取，逐次拉长。
#
# **这是「播十几秒就定住」的直接原因，改这里要小心。** 实测（NAS 上连看 6 分钟）：
# 央视频的媒体清单 URL 只能用几次，同一个地址连取 2~5 次就开始回 403；换一张新票
# 立刻又正常。这本来是几秒钟就能自愈的小抖动，但旧代码按「冷却 30 秒、期间一枪
# 不打上游」处理——窗口里 5 片分片只有约 30 秒，冷却期刚好把画面耗干，于是
# 「播十几秒停住、再等十几秒、跳一下」。30 秒的冷却比 403 本身伤害大得多。
#
# **上限必须短于播放器手里的缓冲**：内置播放器实测只缓冲 8 秒左右（面板上那行
# 「缓冲 8.2s」）。过去序列排到 10、18 秒，一旦退避到第三、四轮，画面必然先耗干
# ——表现就是「播一分多钟转圈九秒、然后定住不动」。所以这里整体压到 5 秒封顶：
# 每一轮都在缓冲撑得住的范围里，403 一恢复立刻就能接上。
_RETRY_DELAYS = (1.0, 2.0, 3.0, 5.0)

# 窗口**已经死透**时的退避曲线（秒）。上面那条 5 秒封顶只适用于「窗口里还有
# 活分片、画面还在走」的情况：那时短退避确实能几秒内接上。
#
# 但窗口一旦超过 ``_STALE_MAX``（45 秒），里面的分片地址已经超出 CDN 留存
# （实测 11 片约 55 秒），无论多快重取都好不了——播放器手上没有一片能播，
# 只能报错、重开。这时再用 5 秒退避就是纯自杀：
#
#   实测（2026-11-25，用户 NAS）：上游对出口 IP 惩罚性限流期间，播放器每 4~5
#   秒重开一次，每次都触发一次同步取清单，每次两发（403 后还会换票重试一次）。
#   退避 5 秒封顶等于给这个循环发通行证，403 计数一小时涨几百，而惩罚期被
#   我们自己一轮轮续着——这就是「越要越死」。
#
# 所以窗口已死时按分钟级退避：先给上游留出解封时间，恢复一次立刻回到 5 秒。
# 连续被拒时按阶梯往上翻（30 秒 → 1 → 2 → 5 → 10 分钟），不再每 30 秒就
# 回来撞一次、把出口的惩罚期一轮轮续住；拿到有效清单后计数清零。
_RETRY_DELAYS_DEAD = (5.0, 15.0, 30.0, 60.0, 120.0, 300.0, 600.0)

# 官方回「应版权方要求，暂停提供直播信号」后，这个台冷却一会儿再问。
# 版权按节目走，一档节目没版权时整档都是这句话，换节目才可能恢复。
_BLACKOUT_COOLDOWN = 180.0
_BLACKOUT = "版权"


def _is_local_dns(message: str) -> bool:
    """这条错误是「本机解析不出来」还是「上游真的拒了」。

    区别很重要：DNS 失败时请求一个字节都没发出去，既不该按上游失败退避，
    也不该进面板那句「上游拒绝过 N 次」——那会让人往错的方向查（去等解封、
    去换 IP，而真正该做的是看一眼 NAS 的 DNS）。
    """
    return "DNS" in message or "解析" in message

# 换票预算：整台实例每分钟最多换这么多张票（只管「冷启动」和「403 换票重取」，
# 抱着旧地址续播不计）。一个台正常播放每分钟只换 1~2 张；被拒时重取一次算一张。
# 把六十多个公开频道扫一遍会在第 31 个被拦住——那正是把出口打进限流的典型动作。
#
# 曾经为了「压限流」降到 20，结果正好卡住正常播放：一个台被 403 打散之后要连着
# 换几次票才接得上，20 张/分钟在中途就见底，换不到票只能干等，画面直接定住。
# 挡住批量扫台真正的闸门是 ScanGuard（按客户端 IP+UA 判定），不是这张总账——
# 总账卡住的是正在看的人。回到 30。
_TICKET_BUDGET = 30
_TICKET_WINDOW = 60.0


class ScanGuard:
    """按客户端拦「批量扫台」，在请求到达上游之前本地回绝。

    实例级换票预算只能看到总账：几台设备各扫几个台，每台都没超自己的节奏，
    加起来照样把 NAS 的出口打进限流。这里按 `IP + UA` 各记一本账：10 秒内
    碰到 6 个不同频道就判定为扫描，之后 30 秒内只允许这个客户端**已经在看**
    的频道继续续播，新频道本地回 429，一枪不打上游。

    正在播的频道不受影响：播放器拿完清单隔两三秒才来取下一份，同一个台
    重复请求不算「碰新台」。扫描通常是每台碰一次、或毫秒级连打两次，都
    判不成在播。
    """

    def __init__(self, limit: int = 6, window: float = 10.0, cooldown: float = 30.0):
        self.limit = max(2, int(limit))
        self.window = max(1.0, float(window))
        self.cooldown = max(1.0, float(cooldown))
        self._lock = threading.Lock()
        self._touches: dict[str, deque] = {}
        self._watching: dict[str, dict[str, float]] = {}
        self._until: dict[str, float] = {}
        self.blocked = 0

    def check(self, client: str, slug: str, now: float | None = None) -> tuple[bool, int]:
        """返回 `(是否放行, 建议重试秒数)`。"""
        now = time.monotonic() if now is None else now
        with self._lock:
            touches = self._touches.setdefault(client, deque())
            watching = self._watching.setdefault(client, {})
            # 只留窗口内的记录；过期就当没碰过。
            while touches and now - touches[0][0] > self.window:
                touches.popleft()
            for key, at in list(watching.items()):
                if now - at > self.window:
                    watching.pop(key, None)
            until = self._until.get(client, 0.0)
            if until and now >= until:
                self._until.pop(client, None)
                until = 0.0
            repeat = slug in watching
            watching[slug] = now
            if until and not repeat:
                self.blocked += 1
                return False, max(1, int(until - now + 0.999))
            if not repeat:
                touches.append((now, slug))
            distinct = {key for _, key in touches}
            if not until and len(distinct) >= self.limit:
                # 本次放行（第 6 个），之后的新频道才挡——正常换台不会被误伤。
                self._until[client] = now + self.cooldown
            return True, 0

    def stats(self) -> dict:
        with self._lock:
            return {
                "clients": len(self._touches),
                "blocked": self.blocked,
                "cooling": sum(1 for until in self._until.values() if until > time.monotonic()),
            }


def _parse_media(text: str, base: str):
    """把媒体清单拆成 ``(头部行, 首个分片序号, [(时长, 绝对地址, 时间戳, 断点)])``。

    不是「能安全拼接」的媒体清单就返回 ``None``：主清单（带 EXT-X-STREAM-INF）、
    带加密 / 初始化段的清单，攒窗口都会攒错，这类还是走原来的直接改写。

    ``#EXT-X-DISCONTINUITY``（预告片 / 广告切回正片时必然出现）不再让整份清单
    退化成「不攒窗口的 3 片原文」——那样短片段播完、清单衔接不上时，播放器会
    回跳到缓冲里残留的旧分片重播，就是「又重复放」。这里把断点作为分片前的
    一个标志位保留下来，输出时原位还原，让播放器知道这里要跳一下而不是回跳。
    """
    if "#EXTINF" not in text or "#EXT-X-STREAM-INF" in text:
        return None
    if "#EXT-X-KEY:" in text or "#EXT-X-MAP:" in text:
        return None
    if "#EXT-X-ENDLIST" in text:
        return None

    head: list[str] = []
    segs: list[tuple[float, str, str, bool]] = []
    seq = -1
    duration = 0.0
    stamp = ""
    discontinuity = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                seq = int(line.split(":", 1)[1].strip())
            except ValueError:
                seq = -1
            continue
        if line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            stamp = line.split(":", 1)[1].strip()
            continue
        if line.startswith("#EXT-X-DISCONTINUITY"):
            discontinuity = True
            continue
        if line.startswith("#EXTINF"):
            body = line.split(":", 1)[1] if ":" in line else ""
            try:
                duration = float(body.split(",", 1)[0].strip())
            except ValueError:
                duration = 0.0
            continue
        if line.startswith("#"):
            head.append(line)
            continue
        segs.append((duration, urllib.parse.urljoin(base, line), stamp, discontinuity))
        stamp = ""
        discontinuity = False

    if not segs:
        return None
    return head, seq, segs


def _segment_range(head) -> int:
    """清单头里「CDN 上还留着的最小序号」；没有这个标签（非央视频）返回 0。"""
    for line in head or ():
        if line.startswith("#EXT-QQHLS-SEGMENT_RANGE:"):
            try:
                return int(line.split(":", 1)[1].split("-", 1)[0])
            except ValueError:
                return 0
    return 0


class _Window:
    """一个频道的分片滑动窗口。

    每次从上游拿到清单就按 ``#EXT-X-MEDIA-SEQUENCE`` 对齐并进去，只保留最近的
    ``_WINDOW_SEGMENTS`` 片。序号接不上（上游跳了好几片）时以新清单为准重来，
    免得窗口里的序号和内容错位——那会让播放器直接报错。
    """

    __slots__ = ("head", "segs", "seq0", "at", "moved_at", "target", "out", "next_out",
                 "fed_at", "chased", "chase_at")

    def __init__(self) -> None:
        self.head: list[str] = []
        self.segs: list[tuple[float, str, str, bool]] = []
        self.seq0 = -1
        self.at = 0.0        # 上次窗口内容更新的时间（清单并进来、或追片追到都算）
        self.moved_at = 0.0  # 上次出现新分片的时间（判断上游有没有冻住）
        # 上次**真正并进一份上游清单**的时刻。追片也会刷新 ``at``，但追片是拿
        # 旧地址换序号，票一到期（约 110 秒）签名就失效——所以得单留一本账，
        # 「多久没真正见过上游清单」到点强制刷一次续票（见 _CHASE_REFRESH）。
        self.fed_at = 0.0
        self.chased = 0      # 靠猜序号追回来多少片（诊断用）
        self.chase_at = 0.0  # 上次追片成功的时刻
        # 上游一片有多长（秒）。不同源的差别很大：聚合源常见 3~6 秒，运营商
        # IPTV 官方源是 10 秒。「多久没滚才算冻住」必须跟着它走，写死就会误判。
        self.target = 0.0
        # 下发给播放器的序号（与 segs 一一对应）。**不直接用上游序号**：央视频
        # 换票时会在两个 CDN 域名之间跳，两边的序号基准差 1~2 片（实测回退过 -1）。
        # 上游序号一旦倒退，下发的 MEDIA-SEQUENCE 也跟着倒退，播放器会认定这是
        # 一份「更旧的清单」而丢在一边——ExoPlayer #2872 里这种现象的结论是
        # 「卡在 buffering 且永不恢复」，正是用户报的「卡住不动、不自恢复」。
        # 所以对外序号自己维护，只增不减；内容仍按上游序号对齐。
        self.out: list[int] = []
        self.next_out = 1

    @property
    def frozen_after(self) -> float:
        """多久没出现新分片才算上游真的冻住了（秒）。

        **不能写死。** 原来固定 10 秒，而湖北移动的官方源一片就是 10 秒——
        滚动周期和判定阈值一样长，只要哪次取清单差了半拍（预取间隔相位、网络
        抖动）就会被判成冻住，于是换线路；换过去窗口重来，十秒后又「冻住」，
        再换回来。播放器看到的就是「一直在自动换源、画面一卡一卡」。

        按「两片再加五秒」算：一片 10 秒的源要 25 秒没滚才算真冻住，一片 4 秒
        的源 13 秒，既不误判也不会真的等到天荒地老。
        """
        if self.target <= 0:
            return _FROZEN_AFTER
        return max(_FROZEN_AFTER, self.target * 2.0 + 5.0)

    def feed(self, head, seq, segs, now: float) -> bool:
        """并进一份新清单，返回是否出现了新分片。"""
        self.at = now
        self.fed_at = now
        if head:
            self.head = head
        if segs:
            # 用这一份清单里最长的分片当「一片多长」。上游偶尔混进一片 10 秒的
            # 广告，用平均会让阈值偏小、更容易误判，取最长更保守。
            # 放在最前面：下面第一个分支会提前 return，写在那之后永远不生效。
            longest = max((seg[0] for seg in segs if seg[0] > 0), default=0.0)
            if longest > 0:
                self.target = longest

        if not self.segs or seq < 0 or not self.out:
            self.seq0 = max(0, seq)
            self._rebase(segs)
            self.moved_at = now
            return True

        have = self.seq0 + len(self.segs)   # 已经有到（不含）
        if seq > have:
            # 断流十几秒再取到时，上游窗口已经滚过去，中间缺一两片。缺的片官方
            # 还留着（清单头的 EXT-QQHLS-SEGMENT_RANGE 是 CDN 上现存的序号范围），
            # 同一主机同一令牌只换文件名里的序号就能取到。补回来播放器才接得上；
            # 不补的话它手里最后一片和新清单第一片之间是断的，VLC / 观屿会跳一段，
            # ExoPlayer 会把它当成序号跳变、重缓冲一次。
            if self._bridge(have, seq, head or self.head):
                # 已经补齐到 seq，下面按正常合并接着走
                pass
            else:
                # 补不上（缺太多、或已超出 CDN 留存范围）：以新清单为准，给第一片
                # 补断点标记，让播放器重置解码器，而不是拿旧缓冲里的画面回跳。
                self._rebase(segs)
                if self.segs:
                    duration, uri, stamp, _disc = self.segs[0]
                    self.segs[0] = (duration, uri, stamp, True)
                self.seq0 = seq
                self.moved_at = now
                return True

        # 序号**回退**（``seq < seq0``）不再当成错误：央视频换票会在两个 CDN 域名
        # 之间跳，两边的序号基准差 1~2 片。这时窗口里的内容其实比新清单更靠后，
        # 所以只接收落在窗口内的那片（顺带把地址换成新域名的那份，票据更新鲜），
        # 比窗口还旧的直接忽略——等它追上来。对外序号不受影响，一直往前。
        added = False
        for index, seg in enumerate(segs):
            pos = seq + index - self.seq0
            if pos >= len(self.segs):
                self.segs.append(seg)
                self.out.append(self.next_out)
                self.next_out += 1
                added = True
            elif pos >= 0:
                old = self.segs[pos]
                if seg[1] != old[1]:
                    # 同一片、新地址。运营商 IPTV 的每份清单都带一个新的
                    # ``IASHttpSessionId``，会话过期后旧地址就 403。窗口里留旧
                    # 地址，播放器补缓冲时正好撞上失效的那份，看着像「随机卡住」。
                    self.segs[pos] = (old[0], seg[1], seg[2] or old[2], old[3])
        if added:
            self.moved_at = now
        while len(self.segs) > _WINDOW_SEGMENTS:
            self.segs.pop(0)
            self.out.pop(0)
            self.seq0 += 1
        return added

    def _bridge(self, have: int, seq: int, head) -> bool:
        """把缺口的几片接回窗口尾部；接不上返回 False。

        能接的前提：
        * 窗口最后一片的地址形如 ``…-<序号>.ts``，且序号正好等于 ``have-1``；
        * 有 ``EXT-QQHLS-SEGMENT_RANGE`` 时，缺的片还得在 CDN 留存范围内
          （``kept <= have``），否则取也是 404——这种最多补到 ``_BRIDGE_MAX`` 片；
        * 没有那个标签时（CCTV-6 这类短分片台），只敢补 3 片：没有留存范围
          作护栏，补多了就是自己编地址。但不补的代价更大——每次清单快一两片
          就整窗重建、给播放器一个 ``DISCONTINUITY``，画面顿一下。

        补出来的片沿用同一主机、同一令牌，只换文件名里的序号——实测同一 token
        下这么做能取到，CDN 不会因为文件名不同而拒。

        时长用上一片的时长估（清单里没有这些片的 EXTINF）。差一两秒没关系：
        播放器按 EXTINF 排时间轴，实际 PTS 由 TS 自己带。
        """
        missing = seq - have
        if not self.segs or missing < 1:
            return False
        kept = _segment_range(head)
        if kept > 0:
            if kept > have:
                return False
            limit = _BRIDGE_MAX
        else:
            # 没有 ``EXT-QQHLS-SEGMENT_RANGE`` 标签的清单（CCTV-6 这类）以前
            # **一律不补**，于是清单只要比窗口快一两片就整窗重建，给播放器一个
            # ``DISCONTINUITY``——解码器重置、画面顿一下。这正是短分片台每
            # 45 秒抖一次的来源。
            #
            # 没有标签不等于取不到：这些台的 CDN 同样留 11 片（约 33 秒），
            # 缺一两片稳稳在留存之内；追片本身也验证过「序号加一可取」。所以
            # 缺得少时照样补，只是不敢像有标签那样补满 10 片——没有留存范围
            # 作护栏，补多了就是自己编地址。4 片 = 12 秒，而这类台的 CDN 实测
            # 留 11 片（33 秒），还在里面。
            limit = 4
        if missing > limit:
            return False
        duration, uri, _stamp, _disc = self.segs[-1]
        match = re.search(r"-(\d+)\.ts(?:\?|$)", uri)
        if not match or int(match.group(1)) != have - 1:
            return False
        each = duration if duration > 0 else self.target
        if not (1.0 <= each <= 15.0):
            return False
        stem = f"-{have - 1}.ts"
        for number in range(have, seq):
            self.segs.append((each, uri.replace(stem, f"-{number}.ts", 1), "", False))
            self.out.append(self.next_out)
            self.next_out += 1
        return True

    # ---- 按序号主动追片（见 _CHASE_REFRESH 那段说明）----
    def chase_next(self) -> tuple[int, str, float] | None:
        """下一片该追的 ``(上游序号, 原型地址, 片长)``；追不了返回 None。

        只认「窗口最后一片的文件名里带 ``-<序号>.ts``，且这个序号正好等于窗口
        算出来的序号」这一种情况。对不上就不追——宁可回去刷清单，也不能把
        猜错的序号发给播放器，那会让整条时间轴错位。
        """
        if not self.segs:
            return None
        duration, uri, _stamp, _disc = self.segs[-1]
        expected = self.seq0 + len(self.segs) - 1
        if expected < 0:
            return None
        match = re.search(r"-(\d+)\.ts(?:\?|$)", uri)
        if not match or int(match.group(1)) != expected:
            return None
        each = duration if duration > 0 else self.target
        if not (0.5 <= each <= 15.0):
            return None
        return expected + 1, uri, each

    def append_chased(self, proto: str, uri: str, each: float, now: float) -> bool:
        """把追回来的一片接到窗口尾部；窗口这段时间里已经动过就丢弃。

        ``proto`` 是发起追片时窗口最后一片的地址。请求是异步的，回来时窗口
        可能已经并进过一份新清单——那种情况下这一片多半是重复的，直接丢掉，
        不要把序号顶歪。
        """
        if not self.segs or self.segs[-1][1] != proto:
            return False
        self.segs.append((each, uri, "", False))
        self.out.append(self.next_out)
        self.next_out += 1
        self.moved_at = now
        self.at = now
        self.chase_at = now
        self.chased += 1
        while len(self.segs) > _WINDOW_SEGMENTS:
            self.segs.pop(0)
            self.out.pop(0)
            self.seq0 += 1
        return True

    def _rebase(self, segs) -> None:
        """整窗重建：内容换成这一份，对外序号从 ``next_out`` 起继续递增。

        **不归零、不回退**。上游换了个 CDN 序号基准时，如果我们跟着把对外序号
        退回去，播放器会认为这份清单比手里的旧，直接丢弃并卡在 buffering。
        """
        self.segs = list(segs)
        base = self.next_out
        self.out = [base + i for i in range(len(self.segs))]
        self.next_out = base + len(self.segs)

    @property
    def first_out(self) -> int:
        """这份清单第一片对外的序号，也就是下发给播放器的 MEDIA-SEQUENCE。"""
        return self.out[0] if self.out else max(0, self.seq0)


    def shrink_to_last(self) -> None:
        """窗口里的分片全过期时，只留最后一片。

        为什么要真的裁掉，而不是「只在正文里少写几行」：下发的 MEDIA-SEQUENCE
        取的是 ``out[0]``。如果正文只发最后一片的序号、窗口却还留着 9 片，等
        上游恢复、新片接在窗口后面，``first_out`` 又会回到那个更小的序号——
        播放器看到序号**回退**，会认定这份清单比手里的旧，直接丢在一边，
        卡在 buffering 永不恢复（ExoPlayer #2872 的结论，也是「卡住不动、
        不自恢复」的老病根）。裁到最后一片，序号就只会往前。

        裁掉的内容本来就是死地址（超出 CDN 留存），丢掉不影响播放。
        """
        if len(self.segs) > 1:
            lost = len(self.segs) - 1
            self.segs = self.segs[-1:]
            self.out = self.out[-1:]
            self.seq0 += lost


    def text(self) -> str:
        # TARGETDURATION 按**窗口里实际的**分片时长重算。上游那份是「最新 3 片」的
        # 值，我们拼出的窗口里可能有更长的片；报小了播放器会按它算刷新节奏和缓冲，
        # 短于实际片长时容易提前判定「这一片还没好」。
        longest = max((seg[0] for seg in self.segs), default=0.0)
        out: list[str] = []
        for line in self.head:
            if line.startswith("#EXT-X-TARGETDURATION"):
                continue
            if line.startswith("#EXT-QQHLS-SEGMENT_RANGE"):
                # 上游「CDN 上还留着哪些序号」的诊断标签，播放器用不上；
                # 留着反而和新拼出来的窗口不一致。
                continue
            out.append(line)
        if longest > 0:
            out.append(f"#EXT-X-TARGETDURATION:{math.ceil(longest)}")
        # 对外序号取自己维护的那串，不用 seq0：上游换 CDN 时序号会回退 1~2 片，
        # 跟着下发会让播放器认定「这份比手里的旧」而卡在 buffering（见 __init__）。
        out.append(f"#EXT-X-MEDIA-SEQUENCE:{self.first_out}")
        # 告诉播放器「从末尾往前数 3 片开始播」。窗口是 6 片，不写这一行的话
        # VLC / 观屿这类外挂播放器会从窗口最前面开始，等于凭空多落后 15 秒；
        # hls.js 自己有 liveSyncDurationCount，会忽略这行。
        tail = sum(seg[0] for seg in self.segs[-3:])
        if len(self.segs) > 3 and tail > 0:
            out.append(f"#EXT-X-START:TIME-OFFSET={-round(tail, 1)}")
        for duration, uri, stamp, discontinuity in self.segs:
            if discontinuity:
                out.append("#EXT-X-DISCONTINUITY")
            if stamp:
                out.append(f"#EXT-X-PROGRAM-DATE-TIME:{stamp}")
            out.append(f"#EXTINF:{duration:.3f},")
            out.append(uri)
        return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# 垫片清单：给 VLC / libVLC 内核的播放器补「缓冲片」
#
# 现象：这类播放器解复用时，读到清单最后一项就停下，不提前去取下一片。于是
# 最新的一整片要等清单里再冒出一片才轮得到它——上游一片 5~9 秒，它手里的内容
# 常常刚好见底，画面停一两秒、自己调大缓冲、卡两三次才顺。上游报的
# TARGETDURATION 越大，它刷清单越慢，断粮越明显。
#
# 对策：在每个分片后面垫一条极短的本机空片，让清单最后一项永远是垫片，最新的
# 整片不再被扣住；TARGETDURATION 报小，逼它按固定节奏来取。垫片是纯 TS 空包，
# 解复用器直接丢弃，不带时间戳，也不改变画面内容。
#
# 只给识别为 libVLC 的请求用；其它播放器下发原清单，互不影响。带加密／分片字节
# 范围／fMP4 初始化段的清单原样下发，不冒险改写（改了反而播不了）。
# ---------------------------------------------------------------------------

# 垫片声明时长（秒）。极小值让它几乎不占播放时间，但必须 > 0 才能是合法的 EXTINF。
_PAD_SECONDS = 0.01
# 开头垫几条：libVLC 冷启动时会跳过清单头两项，不垫就白白少一整片可播。
_PAD_LEADING = 2
# TARGETDURATION 上限：报大会让 libVLC 很久才刷一次清单，长片期间就断粮。
_PAD_TARGET_MAX = 5
# 垫片 TS 包个数。libVLC 一次解复用最多读约 50 个包，垫片必须明显多于这个数，
# 否则一次就读穿、把垫片当成流尾（播完）。空包 188 字节：同步字节 0x47 +
# PID 0x1FFF（空包标志）+ 其余填充。
_PAD_TS_PACKETS = 200
_PAD_TS_BODY = (bytes([0x47, 0x1F, 0xFF, 0x10]) + b"\xff" * 184) * _PAD_TS_PACKETS

# 这些标签出现时清单结构特殊，垫片化会破坏它们，原样下发。
# 注意 DISCONTINUITY **不在**这里：它只是「这一片之前换个时间轴」的标记，
# 原位保留即可，不能因为一个广告断点就放弃整份清单——央视频切回正片必带它。
_PAD_UNSAFE = re.compile(
    r"^#EXT-X-(?:KEY|MAP|BYTERANGE|ENDLIST|PART|STREAM-INF)\b", re.M
)
# libVLC / VLC 的 UA 特征（大小写不敏感）。观屿、Ceau 等外挂播放器基于 libVLC，
# UA 里带 VLC/LibVLC 字样。
_VLC_UA = re.compile(r"(?:^|\s)(?:VLC|LibVLC)/", re.I)


def pad_body() -> bytes:
    """垫片分片的字节内容：一段 TS 空包。返回常量本身（调用方不要改）。"""
    return _PAD_TS_BODY


def is_vlc_ua(user_agent: str) -> bool:
    """这个 UA 是不是 VLC / libVLC 内核的播放器。"""
    return bool(_VLC_UA.search(user_agent or ""))


def padded_playlist(text: str, pad_url: str) -> str | None:
    """给 VLC 内核生成一份「末项永远是垫片」的清单；不改写成则返回 None。

    ``pad_url`` 是本机垫片端点的绝对地址（含密码段）。整片声明时长减去垫片
    时长，保证「整片 + 垫片」相加等于上游真实时长，播放器不会在片边界重算时间线。
    序号翻倍：上游第 n 片排在 2n、它的垫片排在 2n+1，这样同一片在每次刷新里的
    序号稳定，已经播过的项不会被当成新片。

    **三个必须原样带过来的标记**（早期版本把它们丢了，垫片反而造成卡顿）：

    - ``#EXT-X-START``：直播起点。原清单按「离末尾 3 片」给出，丢掉它 VLC 就会
      从窗口最旧的一片开始播，落后几十秒、还容易撞上 CDN 已回收的片。这里保留
      原值，并至少给到 3 个 ``TARGETDURATION``（RFC 8216 要求起点不落在末尾
      3 个 target duration 内）；没有原值时按窗口总时长合成一个。
    - ``#EXT-X-PROGRAM-DATE-TIME``：每片的真实时间。丢了它播放器只能拿窗口
      第一片的时间当直播起点，同样会贴到最旧那头。
    - ``#EXT-X-DISCONTINUITY``：广告切回正片的时间轴断点。它不再是「跳过整份
      清单」的理由，原位保留在对应整片之前，让播放器重置解码器而不是回跳。
    """
    if not pad_url:
        return None
    body = str(text).replace("\r", "")
    if _PAD_UNSAFE.search(body):
        return None

    try:
        first = int(re.search(r"^#EXT-X-MEDIA-SEQUENCE:\s*(\d+)", body, re.M).group(1))
    except (AttributeError, ValueError):
        return None

    start_offset: float | None = None
    match = re.search(r"^#EXT-X-START:TIME-OFFSET=(-?[\d.]+)", body, re.M)
    if match:
        try:
            start_offset = float(match.group(1))
        except ValueError:
            start_offset = None

    segs: list[tuple[float, str, str, bool]] = []
    duration: float | None = None
    stamp = ""
    discontinuity = False
    for line in body.split("\n"):
        value = line.strip()
        if value.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            stamp = value
            continue
        if value.startswith("#EXT-X-DISCONTINUITY"):
            discontinuity = True
            continue
        if value.startswith("#EXTINF:"):
            try:
                duration = float(value[8:].split(",", 1)[0])
            except ValueError:
                duration = None
        elif value and not value.startswith("#"):
            # 只垫 TS 分片；m4s / fMP4 之类不碰
            if not duration or duration <= _PAD_SECONDS or not re.search(r"\.ts(?:$|\?)", value, re.I):
                return None
            segs.append((duration, value, stamp, discontinuity))
            duration = None
            stamp = ""
            discontinuity = False
    if not segs:
        return None

    pad_line = [f"#EXTINF:{_PAD_SECONDS:.3f},", pad_url]
    out = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        f"#EXT-X-MEDIA-SEQUENCE:{first * 2 - _PAD_LEADING}",
        f"#EXT-X-TARGETDURATION:{_PAD_TARGET_MAX}",
    ]
    # 总真实时长（垫片与整片的时长互相抵消，所以就是各整片之和）。
    total = sum(seg[0] for seg in segs)
    floor = float(3 * _PAD_TARGET_MAX)
    if start_offset is None:
        start_offset = -min(floor, total) if total > 0 else None
    elif start_offset > -floor:
        # 原清单给的起点太贴边缘（比如上游一片只有 4 秒、3 片才 12 秒），
        # 垫片把 TARGETDURATION 压到 5 之后就不合规了，往后退到 15 秒。
        start_offset = -floor
    if start_offset is not None:
        out.append(f"#EXT-X-START:TIME-OFFSET={start_offset:.1f}")
    for _ in range(_PAD_LEADING):
        out.extend(pad_line)
    for duration, url, stamp, discontinuity in segs:
        if discontinuity:
            out.append("#EXT-X-DISCONTINUITY")
        if stamp:
            out.append(stamp)
        out.extend([f"#EXTINF:{duration - _PAD_SECONDS:.3f},", url])
        out.extend(pad_line)
    return "\n".join(out) + "\n"


class Relay:
    """按频道缓存上游地址，并把清单改写成播放器能直接用的形式。

    ``resolver(slug)`` 应该返回 ``(playurl, 该流需要的 UA)``；调用方可传
    自己的实现，测试里可以塞假的。

    ``mode``:

    ``direct``  清单里的地址换成上游绝对地址，分片由播放器直连 CDN（默认，最流畅）
    ``proxy``   分片也经本机转发，只在播放器直连放不出来时用
    """

    def __init__(
        self,
        resolver,
        *,
        timeout: float = 8.0,
        seg_timeout: float = 20.0,
        retry_gap: float = 20.0,
        prefetch_every: float = _PREFETCH_EVERY,
        addr_ttl: float = 300.0,
        stale_max: float = _STALE_MAX,
        cache_bytes: int = 96 * 1024 * 1024,
        cache_ttl: float = 300.0,
        mode: str = "direct",
        auto_switch: bool = True,
        warm: bool = True,
        upstream_denied=None,
        plain_http: bool = True,
        relay_ysp: bool = True,
        ysp_ip_mode: str = "auto",
    ):
        self._resolver = resolver
        # 上游自己的出口级冷却回调（央视频 8 次拒绝后停 30 秒）。只挡「手里没有
        # 可用地址」的冷启动请求；正在播的台照常用旧地址/旧窗口顶住，不重演
        # 过去整台冷却 30 秒导致画面定住的回归。
        self._upstream_denied = upstream_denied if callable(upstream_denied) else None
        # 解析器支持不支持「换下一路」。老实现只有一个参数，这里探测一次，
        # 免得为了一个可选参数让所有调用方（含测试里的假解析器）都得改。
        try:
            self._resolver_rotates = "rotate" in inspect.signature(resolver).parameters
        except (TypeError, ValueError):
            self._resolver_rotates = False
        self._mode = mode if mode in ("direct", "proxy") else "direct"
        # 央视频分片直连时是否降成 http（见 _PLAIN_SUFFIX）。**只在关掉转发时才
        # 有意义**：转发之后播放器连的是本机，不存在播放器做 TLS 握手这回事。
        self._plain_http = bool(plain_http)
        # 央视频分片是否经本机转发（默认开）。见 target() 的说明：这一层是唯一
        # 能纠正「地址族选错就被 403」的地方，播放器自己直连做不到。
        self._relay_ysp = bool(relay_ysp)
        # 央视频取清单用哪条地址族：跟面板上「央视频 → 地址族」那个下拉一致。
        # 以前这里写死 auto，面板选「仅 IPv4」只管住了换票，取清单仍旧先试 IPv6
        # ——设置和实际行为对不上，出故障时连用它排除都做不到。
        self._ysp_ip_mode = ysp_ip_mode if ysp_ip_mode in ("auto", "ipv4", "ipv6") else "auto"
        self._ysp_http: HttpClient | None = None
        # 播放中是否允许换到同台的下一条线路。关掉之后只「换票重取同一个地址」，
        # 不再换线路——线路之间来回跳的时候用面板上那个开关先稳住画面。
        self._auto_switch = bool(auto_switch)
        # 是否启用后台预取。关掉之后就退回「每次请求同步去上游」，只给测试用。
        self._warm = warm
        self._timeout = timeout
        self._seg_timeout = seg_timeout
        self._retry_gap = retry_gap
        # 有人在看时，后台每隔这么久替播放器去上游要一次新清单。
        # 调小=更实时但更费出口配额，调大=省配额但滞后一点。
        self._prefetch_every = max(0.5, float(prefetch_every))
        # 「新鲜的」判定要跟着预取节奏走：预取间隔调大到 10 秒时，窗口本来就
        # 会老到 10 秒，若还按固定 6 秒判，每次请求都被标成「旧的那份」。
        self._fresh_age = max(_FRESH_AGE, self._prefetch_every + 2.0)
        self._addr_ttl = addr_ttl
        self._stale_max = stale_max
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, str, str]] = {}   # slug -> (票出生时间, 当前入口地址, UA)
        # 央视频的主/备入口轮换表：slug -> {urls, idx, at, born}。
        # ``at`` 是当前入口开始用的时刻，``born`` 是这张票的出生时刻。
        # 运营商的源不进来（它们没有备用域名，一张票能一直拉）。
        self._entries: dict[str, dict] = {}
        # 入口 -> 冷却到期时刻。刚被 403 的入口在这一分钟内不再选。
        self._entry_bad: dict[str, float] = {}
        # 最近发生的「异常事件」（环形缓冲，新的在后）。面板和日志都读它。
        # 在这之前服务端一条运行日志都没有：用户说「卡了」，手上只有三个累计
        # 计数，分不清是上游拒、本地退避还是窗口没推进，只能靠猜。
        self._events: deque[tuple[float, str, str]] = deque(maxlen=40)
        self.ticket_rotations = 0   # 重新取票次数（两个入口都用满才换，见 _TICKET_TTL）
        self.entry_switches = 0     # 主 → 备入口切换次数（不重新取票）
        # 分片被拒后换备用入口救回的次数。和 entry_switches 分开记：前者是
        # 清单侧，后者曾经完全不存在，分片被拒只能干等——这个数能直接看出
        # 「分片救援」到底有没有在工作。
        self.segment_entry_switches = 0
        # 最近一次失败的时刻。**只做诊断**，调度看的是下面的 _next_try：
        # 「失败过」不代表「现在不能试」，这行区别是这一版的核心。
        self._failed: dict[str, float] = {}
        self._errors: dict[str, str] = {}                     # slug -> 最近一次错误
        # 连接层失败的**真实原因**（url -> ``resp.error``）：状态码 0 只是
        # 「没连上」这一个结论，底下可能是 DNS 解析失败、TLS 被掐、还是连超时。
        # 以前 ``_fetch`` 拿到 0 就把原因丢了，面板和日志只剩一句「上游返回 0」，
        # 分不清是 NAS 自己的 DNS 抽风还是那个节点不通——等于盲修。
        self._fetch_notes: dict[str, str] = {}
        # slug -> 上次为「连不上」换新票的时刻。换票是最贵的一步，必须节流。
        self._cold_reticket: dict[str, float] = {}
        self._flights: dict[str, threading.Lock] = {}         # slug -> 拉清单的去重锁
        # 分片窗口（按频道，不按对外地址）：同一个台无论是内网还是反代访问，
        # 都用同一份窗口，不会因为换了个域名访问就从头攒。
        self._windows: dict[str, _Window] = {}
        # 拼不了窗口的清单（主清单 / 加密流）原文放这里，key -> (时间, 原文, 基准地址, 序号)
        self._raw: dict[str, tuple[float, str, str, int]] = {}
        # 最近一次有人要清单的时间。只有还在被观看的台才值得后台去预取，
        # 否则几十个台一起刷就是自己把出口 IP 敲到 403。
        self._active: dict[str, float] = {}
        self._ticker: threading.Thread | None = None
        self._stuck_note: dict[str, float] = {}               # slug -> 上次报告冻住的时间
        self._stuck_streak: dict[str, int] = {}               # slug -> 连续几次判定冻住
        self._reticket_at: dict[str, float] = {}              # slug -> 上次为「冻住」换票的时间
        # slug -> 连续几次撞上 iretcode=8（节目切换空档）。只用来决定这次歇多久，
        # 见 _mark_failed 里那条分支——它不是「台坏了」，是「这会儿没信号」。
        self._transient_hits: dict[str, int] = {}
        # 每个台上一次请求时刻。用来判断「真的有播放器在看」：两次请求间隔
        # 落在 (_PLAYING_MIN_GAP, _PLAYING_WINDOW] 才算，扫台碰不到这个区间。
        self._hits: dict[str, float] = {}
        # ---- 换台预热 ----
        # slug -> 订阅顺序里的下一个台。由 service 在拼订阅时注入（只有那里知道
        # 真实顺序），relay 只负责「什么时候去取」。
        self._neighbors: dict[str, str] = {}
        self._warm_due: dict[str, tuple[float, str]] = {}   # 目标台 -> (到点时刻, 触发台)
        self._warm_at: dict[str, float] = {}                # slug -> 上次尝试预热的时刻
        self._warm_busy = False
        self.warm_runs = 0                                  # 预热实际发起的次数（诊断用）
        # 这个台下次可以再敲上游的时刻。403 后按 ``_RETRY_DELAYS`` 逐次拉长，
        # 但只算「几秒级」——以前是 30 秒，窗口里的分片刚好被耗干。
        self._next_try: dict[str, float] = {}
        # 这个台连续 403 了几次。成功取到清单就清零，决定下一次退避多久。
        self._retry_hits: dict[str, int] = {}
        # 这个台正「应版权方要求停播」→ 冷却到此为止，期间本地直接回同一句话。
        self._blackout: dict[str, float] = {}
        # 换票时刻（只留最近一分钟）：整台实例的取票预算，见 _take_ticket。
        self._ticket_times: deque[float] = deque()
        # 正在后台补货的台：同一个台不重复开线程
        self._refreshing: set[str] = set()
        self._segments = _SegmentCache(cache_bytes, cache_ttl)
        # 同一片正在向上游取时的「取货中」标记：后来者等它取完直接命中缓存，
        # 不发第二个请求。多台设备同时播同一个台时，这一条决定出口会不会被
        # 判成并发过高（见 resource()）。
        self._inflight_lock = threading.Lock()
        self._inflight: dict[str, threading.Event] = {}
        # ---- 分片预取 ----
        # 「同一片并发合并」只对**恰好同一片**有效。三台设备看同一个台时，它们的
        # 播放进度天然错开 1~2 片，于是变成三条互不相干的请求流，出口速率直接 ×3
        # ——用户现场就是「一台没事、两台没事、第三台开始两分钟被限流」。
        #
        # 预取把「客户端正在看的下一片」提前取好放进缓存：谁先到就替所有人取一次，
        # 后面来的直接命中。稳态下上游请求固定 **1 次/片**，与设备数无关，三台
        # 和一台对上游长得一样。
        #
        # 预取只由「客户端真的请求了某片」触发，取它的下一片，绝不沿预取结果继续
        # 往前推——那样会一路取到直播边缘之外，换回一堆 404，还白白多打请求。
        self._prefetch_q: queue.Queue = queue.Queue(maxsize=8)
        self._prefetch_queued: set[str] = set()
        self._prefetch_lock = threading.Lock()
        self._prefetch_thread: threading.Thread | None = None
        self._prefetch_pause_until = 0.0    # 预取碰到 403 就先停一会儿，别加剧
        self.prefetched = 0                 # 预取成功放进缓存的次数（诊断）
        self.prefetch_failed = 0            # 预取失败次数（只统计，不算进的 failures）
        # ---- 按序号主动追片（见 _CHASE_REFRESH 那段说明）----
        # 和上面的分片预取是两件事：预取只取「清单里已经列出来的下一片」，绝不
        # 越过直播边缘；追片是**自己把序号加一**去要一片还没被列出来的，用来把
        # 9 秒的短窗口持续撑满。所以线程、失败计数都分开记。
        #
        # 一个在播台一条线程：追片要按「一片一片」的节奏精确落地，交给 1 秒节拍
        # 的后台轮询会慢成 3.8 秒一片（见 _chase_loop 的说明）。在播台通常只有
        # 一两个，线程数可控；台一停播线程自己退出。
        self._chase_threads: dict[str, threading.Thread] = {}
        self._chase_lock = threading.Lock()
        self._chase_miss: dict[str, int] = {}     # slug -> 连续追不到几次
        self._chase_cool: dict[str, float] = {}   # slug -> 追片冷却到期
        # slug -> 连续几次「分片被上游拒绝」（403/417）。和追片的 miss 分开记：
        # 这一本账是**播放器侧**的取片，追片停了它也照样在发生。
        self._seg_reject: dict[str, int] = {}
        # 因「票被拒」而作废过票据的台。新票一进来（``_absorb``）就解除追片冷却，
        # 不白等 ``_CHASE_RESUME`` 那十几秒——窗口只有 9 秒，等不起。
        self._resume_chase: set[str] = set()
        # slug -> 上次主动作废票据的时刻。被拒是每两片一次的事件，不节流就会
        # 「两片换一张票」，反而把出口打进更深的限流。
        self._forced_at: dict[str, float] = {}
        # slug -> 下一片该去要的**绝对**时刻。不用「距上次多久」，是因为那会
        # 把每次的调度误差累加进去：一片 3 秒、每次晚半秒，十片就落后五秒。
        self._chase_due: dict[str, float] = {}
        # slug -> 下次可以再排一次「续票」的时刻。续票和追片现在是并行的：
        # 续票失败不再让追片停，所以得有个节流，别每秒都排一次。
        self._chase_renew_at: dict[str, float] = {}
        self.chased = 0                           # 追片成功次数（诊断）
        self.chase_failed = 0                     # 追片失败次数（只统计）
        self._chase_on = str(os.environ.get("HDIPTV_CHASE", "1")).strip() not in ("0", "off", "false")
        self._prefetch_on = str(os.environ.get("HDIPTV_SEG_PREFETCH", "1")).strip() not in ("0", "off", "false")
        # 最近向上游要分片的时刻（只记真正发出去的，命中缓存不算）。
        # 面板上「上游取片/分」就是它的长度：一台设备正常播放约 15 次/分，
        # 三台同看如果还是十几，说明缓存和合并真的在干活；如果到了 45，
        # 那就是三条独立的流（不同线路/清晰度），不是同一路被放大了。
        self._up_times: deque[float] = deque(maxlen=1024)
        self._notify = None                                   # 日志出口，由 service 接上
        self.failures = 0                                     # 累计失败次数（只算上游）
        # 本机 DNS 解析失败：请求一个字节都没发出去，和「上游拒绝」是两件事。
        # 以前混在 failures 里，面板会说「上游拒绝过 1 次（域名解析失败）」，
        # 让人以为是上游在拒——实际是 NAS 的 DNS 或路由器抽风。
        self.dns_failures = 0
        self.stale_served = 0                                 # 用旧清单兜住的次数
        # 最近一次失败的**时间**和原因。计数是自本次启动累计、永不清零，面板
        # 要判断「现在还在失败」还是「早就恢复了」只能靠时间戳——否则白天
        # 限流一次，黄条会挂一整天。
        self.last_failure_at = 0.0
        self.last_failure_message = ""
        self.last_dns_failure_at = 0.0
        self.last_dns_failure_message = ""
        # 面板上「出口退避」那一格的数字，跟着按台的退避一起动。
        # **只给面板看，不再参与调度**：以前它会让一个台被拒就停掉所有台的
        # 后台刷新，等于别人一个坏台害你看不了 CCTV-1。
        self._forbidden_until = 0.0
        self._forbidden_trips = 0        # 连续「主备入口都 403」的次数，用来按阶梯拉长冷却
        # 出口预算（令牌桶）：正常播放每个台 5 秒才要一次清单，很闲；但播放器
        # 刷新订阅、检测可用性时会几十秒内把每个台的 /live/xxx.m3u8 全 GET 一遍，
        # 一次几十个请求打上去，正好撞上游的按 IP 限频——被限之后连正在看的人
        # 都会一起 403。这里把「向上游要清单」的总速率卡住，超出就先用缓存顶着。
        self._rate = 1.2          # 每秒最多向上游要 1.2 次清单
        self._burst = 10.0        # 允许的瞬时突发
        self._tokens = self._burst
        self._tokens_at = time.monotonic()
        self._bucket_lock = threading.Lock()
        self.throttled = 0        # 因预算不足而没去上游的次数

    def _take_token(self, wait: float = 4.0) -> bool:
        """取一个出口配额，等不到就返回 False（调用方用缓存顶住）。"""
        deadline = time.monotonic() + wait
        while True:
            with self._bucket_lock:
                now = time.monotonic()
                self._tokens = min(
                    self._burst, self._tokens + (now - self._tokens_at) * self._rate
                )
                self._tokens_at = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return True
                need = (1.0 - self._tokens) / self._rate
            if time.monotonic() + need > deadline:
                return False
            time.sleep(min(need, 0.25))

    def _take_ticket(self) -> bool:
        """取一张「换票」配额：整台实例每分钟 _TICKET_BUDGET 张。

        ``_take_token`` 管的是「向上游要清单」的总速率，这个管的是更贵的那一步：
        调央视频的取票接口。它按出口 IP 风控，被判定成异常流量之后换新票也全是
        403，而且会连累正在看的人。播放器「刷新预览图 / 检测可用性 / 失败换台」
        会把六十多个台挨个点一遍，正好是这个形态，所以必须有硬上限。

        只拦冷启动：已经在播的台地址还在（``_addr_ttl`` 内）根本不走这里。
        """
        now = time.monotonic()
        with self._bucket_lock:
            while self._ticket_times and now - self._ticket_times[0] > _TICKET_WINDOW:
                self._ticket_times.popleft()
            if len(self._ticket_times) >= _TICKET_BUDGET:
                return False
            self._ticket_times.append(now)
            return True

    def _note_hit(self, slug: str) -> bool:
        """记一次清单请求，返回「这个台是否真的有播放器在看」。

        判定靠两次请求的间隔：播放器拿完清单要隔两三秒才会再来；扫台是每台
        碰一次，或者毫秒级连打两次。只有落在这个区间才值得为它开后台刷新——

        * 间隔太短（≤ _PLAYING_MIN_GAP）：同一批并发请求，不是「在播」的证据；
        * 间隔太长（> _PLAYING_WINDOW）：播放器早走了，重新开始看时先按「不在播」
          处理，这一次同步取清单，随后自然进入在播状态。
        """
        now = time.time()
        entered = False
        with self._lock:
            previous = self._hits.get(slug)
            gap = now - previous if previous is not None else 0.0
            self._hits[slug] = now
            playing = _PLAYING_MIN_GAP < gap <= _PLAYING_WINDOW
            if playing:
                entered = slug not in self._active
                self._active[slug] = now
        # 刚进入「有人在看」才排一次预热。判定「在播」要求同一个台被反复请求，
        # 所以连点换台（每台只碰一次）永远走不到这里——那正是必须避免预热的时候。
        if entered:
            self._plan_warm(slug)
        return playing

    # ---------------- 换台预热 ----------------
    def set_neighbor_map(self, mapping: dict[str, str] | None) -> None:
        """注入「订阅顺序里下一个央视频台」。传空表示关闭预热。

        顺序只有 service 知道（它在拼订阅时按模块分组排序），这里不猜。
        """
        with self._lock:
            self._neighbors = dict(mapping or {})

    def _plan_warm(self, slug: str) -> None:
        """给这个台的「下一个台」排一次预热，延迟 _WARM_DELAY 执行。"""
        with self._lock:
            target = self._neighbors.get(slug)
            if not target or target == slug:
                return
            now = time.time()
            if now - self._warm_at.get(target, 0.0) < _WARM_MIN_GAP:
                return
            due = self._warm_due.get(target)
            if due is not None and now < due[0]:
                return
            self._warm_due[target] = (now + _WARM_DELAY, slug)

    def warm_async(self, slug: str) -> None:
        """把预热丢到独立线程：它可能要等退避、也可能慢，不能拖住刷新循环。

        已经在预热别的台时直接放弃——预热是锦上添花，不值得为它排队。
        """
        with self._lock:
            if self._warm_busy:
                return
            self._warm_busy = True
        threading.Thread(
            target=self._warm_worker, args=(slug,), name="hd-iptv-warm", daemon=True
        ).start()

    def _warm_worker(self, slug: str) -> None:
        try:
            self.warm(slug)
        except Exception:  # noqa: BLE001 - 预热失败只是回到原来的慢，不能影响别的台
            pass
        finally:
            with self._lock:
                self._warm_busy = False

    def warm(self, slug: str) -> bool:
        """替「还没人看」的台先把票据和清单取回来，返回是否真的取了。

        - **不吃在播台的额度**：出口余量低于 ``_WARM_MIN_TOKENS`` 就不做；
        - **失败不留痕**：不记失败计数、不设退避、不写运行日志（走 ``soft``），
          否则一次预热失败会把目标台标成「刚被拒」，用户切过去反而被挡在门外；
        - **不顶掉新鲜缓存**：45 秒内取过就什么都不做。
        """
        now = time.time()
        with self._lock:
            if now - self._warm_at.get(slug, 0.0) < _WARM_MIN_GAP:
                return False
            # 记「尝试」而不是「成功」：失败了也不该在 20 秒内反复试。
            self._warm_at[slug] = now
            window = self._windows.get(slug)
            raw = self._raw.get(slug)
            if window is not None and window.segs and now - window.at <= _WARM_VALID:
                return False
            if raw is not None and now - raw[0] <= _WARM_VALID:
                return False
            if now < self._next_try.get(slug, 0.0):
                return False
            if self._blackout.get(slug, 0.0) > now:
                return False
        if self._token_level() < _WARM_MIN_TOKENS:
            return False
        if not self._take_token(0):
            return False
        try:
            text, base = self._fetch_raw(slug, soft=True)
        except Exception:  # noqa: BLE001 - 预热失败不改变任何状态
            return False
        self._absorb(slug, text, base)
        self.warm_runs += 1
        return True

    def _token_level(self) -> float:
        """还剩几个出口配额（只做预测，不扣）。"""
        with self._bucket_lock:
            now = time.monotonic()
            self._tokens = min(self._burst, self._tokens + (now - self._tokens_at) * self._rate)
            self._tokens_at = now
            return self._tokens

    # ---------------- 上游 ----------------
    def _call_resolver(self, slug: str, rotate: bool) -> tuple[str, str]:
        """调解析器，``rotate=True`` 表示「这一路不行，换下一路」。

        解析器是构造时从外面塞进来的，老实现只有一个参数。这里先探测签名，
        免得为了一个可选参数把所有调用方（含测试里的假解析器）都改一遍。

        「自动换源」关掉时这里统一把 ``rotate`` 吞掉：换票（``fresh``）照旧，
        换线路不再发生。收在一处的好处是——上面三条换线入口（上游 403、清单
        冻住、冻结换票）不会漏掉任何一个，不用逐处再判断开关。
        """
        if rotate and not self._auto_switch:
            rotate = False
        if rotate and self._resolver_rotates:
            return self._resolver(slug, rotate=True)  # type: ignore[call-arg]
        return self._resolver(slug)

    def _serve_entry(self, slug: str, now: float) -> tuple[str, str]:
        """挑当前没被标坏的地址。**调用方必须已持 self._lock。**

        返回 ``(地址, 切换说明)``：没切换时说明为空串；没有可用入口时地址为空。

        只按 403 切，不按时间切。2026-11-26 实测票寿命有 60/110/258 秒三种，
        写死 55 秒切入口是过度拟合：对 258 秒的长寿票浪费一次切换，对提前失效
        的票又太晚。入口什么时候坏，只有上游的 403 说了算——所以切入口的触发
        统一收到 403 那条链（``_rotate_entry`` / ``_fetch_with_entry_failover``），
        这里只负责把「还没被标坏的当前入口」原样交出去。
        """
        ent = self._entries.get(slug)
        hit = self._cache.get(slug)
        if not ent or not hit:
            return "", ""
        if now - ent["born"] > _TICKET_TTL:
            return "", ""
        urls = ent["urls"]
        idx = ent["idx"]
        current = urls[idx] if 0 <= idx < len(urls) else ""
        if current and self._entry_bad.get(current, 0.0) <= now:
            return current, ""
        return "", ""

    def _rotate_entry(
        self, slug: str, hold: float = _ENTRY_COOLDOWN, reason: str = "被拒"
    ) -> bool:
        """当前入口刚被上游拒：标坏它并立刻切到下一个，返回是否切成功。

        这是现在唯一的换入口触发点——不再按固定时间切。播放器正等着这一份
        清单/分片，换到备份入口往往是立刻恢复（实测主入口 403 时备份入口
        还是 200）。没有下一个可用入口就返回 False，由上层进入退避。

        ``reason`` / ``hold`` 给「连不上」那条路用：那种失败不是上游的判断，
        熄火时间要短得多（见 ``_ENTRY_BLIP``），日志也不该说「被拒」——那会
        把一次网络抖动误导成限流。
        """
        now = time.time()
        note = ""
        with self._lock:
            ent = self._entries.get(slug)
            hit = self._cache.get(slug)
            if not ent or not hit:
                return False
            urls = ent["urls"]
            idx = ent["idx"]
            if 0 <= idx < len(urls):
                self._entry_bad[urls[idx]] = now + hold
            for nxt in range(idx + 1, len(urls)):
                if self._entry_bad.get(urls[nxt], 0.0) > now:
                    continue
                ent["idx"] = nxt
                ent["at"] = now
                self._cache[slug] = (ent["born"], urls[nxt], hit[2])
                self.entry_switches += 1
                note = f"入口{reason}，换到备用入口（第 {nxt + 1}/{len(urls)} 个）"
                break
            else:
                return False
        if note:
            self._event(slug, note)
        return True

    def upstream(
        self, slug: str, *, fresh: bool = False, rotate: bool = False, soft: bool = False
    ) -> tuple[str, str]:
        """取该频道当前可用的上游地址与 UA。

        ``fresh=True`` 表示「刚被上游拒绝，想换一个」，受冷却时间约束：
        短时间内重复失败只试一次，避免把接口敲到限流。

        ``rotate=True`` 是更重的一档：不只是换一张票，而是**换一条线路**。
        频道级 slug 下同一个台挂着好几条源，第一路 403 了就轮到第二路——
        这是「列表里只写一行」还不会「一挂就播不了」的关键。

        ``soft=True`` 给预热用：失败不记统计、不设退避。预热只是「提前试试」，
        失败后用户切过去会当场重试，不该被预热留下的退避挡在门外。

        三道闸，任何一道关着就**一枪不打上游**：

        1. 这个台刚被拒（主备全 403）→ 冷却 30 秒；
        2. 这个台正版权停播 → 冷却到点再问；
        3. 换票预算用完 → 本地直接回错，别把出口 IP 打进限流。
        """
        now = time.time()

        # 「自动换源」关掉时，换线在入口就归一成「换票重取同一个地址」。
        # 必须在下面清窗口之前处理：否则线路没换、窗口却按「换了线路」清空了，
        # 播放器手里的清单会突然变短，看起来就像画面断了。
        rotate = bool(rotate) and self._auto_switch

        # 静态源（地址直接编在 slug 里）：没有票要换、没有版权停播要判，也不该
        # 占「换票预算」——直接返回，一个接口请求都不打。放在最前面，是为了让它
        # 完全不碰下面那套给央视频设计的退避 / 预算逻辑。
        static = static_url(slug)
        if static:
            return static, slug_ua(slug)

        # 换线路一定意味着要重新向上游要地址，不能走「手里还有旧地址就照旧给」。
        # 只对支持换线的解析器生效：央视频那类源只有一条路，清了窗口反而会让
        # 播放器手里的清单突然变短。
        if rotate and self._resolver_rotates:
            fresh = True
            # 旧线路攒下的分片窗口必须丢掉：新线路的分片地址完全是另一套，
            # 混在一起发出去，播放器会去取一堆已经不属于这条线路的分片。
            with self._lock:
                self._windows.pop(slug, None)
                self._raw.pop(slug, None)

        with self._lock:
            hit = self._cache.get(slug)
            # 「这个台下次可以再敲」的时刻。注意它只有几秒（见 _RETRY_DELAYS），
            # 不再是 30 秒——那 30 秒恰好是画面被耗干的时间。
            retry_at = self._next_try.get(slug, 0.0)
            blackout_until = self._blackout.get(slug, 0.0)

        if blackout_until > now:
            # 官方说这个台「应版权方要求暂停提供直播信号」。一档节目没版权时整档
            # 都是这句话，播一次问一次没有任何意义，只会一次张票往外打。
            raise RelayError(self._errors.get(slug, "该频道应版权方要求暂停直播"))

        entry_note = ""
        keep = ""
        if hit and not fresh:
            with self._lock:
                if not _is_ysp_url(hit[1]):
                    # 运营商 / 聚合源：一张票能拉很多次，只按地址 TTL 复用。
                    if now - hit[0] <= self._addr_ttl:
                        return hit[1], hit[2]
                    fresh = True
                else:
                    # 央视频：优先在当前入口上继续，只有被 403 标坏才换备份；
                    # 两个都坏了、或票龄超过 _TICKET_TTL 才重新取票。
                    keep, entry_note = self._serve_entry(slug, now)
                    if not keep:
                        self.ticket_rotations += 1
                        fresh = True
            if keep:
                if entry_note:
                    self._event(slug, entry_note)
                return keep, hit[2]

        if retry_at > now and not fresh:
            # 刚被上游拒过，退避期还没到点：手里有旧地址就继续用（播放器那边
            # 的窗口还在放），没有就把上次的错抛出去。
            if hit:
                return hit[1], hit[2]
            raise RelayError(self._errors.get(slug, "上游暂时不可用，稍后自动重试"))

        # 出口级退避（``_forbidden_until``）**只停后台预取**，不挡这里的同步取：
        # 一个台 403 就把所有台一起关掉，等于别人一个坏台害你看不了 CCTV-1。
        # 真正防「批量扫台把出口敲爆」的是下面那张换票预算，按 IP 记账的口径更准。

        # 上游出口级冷却中（央视频连续拒绝后的 30 秒）就不再为**新频道**敲门。
        # 手里有旧地址的照旧续播——过去把正在看的台一起冻 30 秒，正好耗干窗口
        # 里那几片，是「播十几秒停一下」的回归点，这里明确避开。
        #
        # 只挡「从来没成功拿到过地址的台」（``not hit``）：地址过期要换票的
        # 在播台照样放行。之前写的是 ``not hit or fresh``，等于在播台地址一过
        # TTL 就被冻住，而它手里的缓冲只有几秒——那是「播一分多钟后彻底不动、
        # 换回来也不播」的直接来源。
        if self._upstream_denied and self._upstream_denied() and not hit:
            raise RelayError("央视频上游限流中，约 30 秒后自动恢复")

        if not hit or fresh:
            # 只有真的要向接口要一张新票时才记预算。抱着旧地址续播不计。
            if not self._take_ticket():
                if hit:
                    return hit[1], hit[2]
                raise RelayError("正在批量请求频道，稍后自动恢复")

        try:
            url, ua = self._call_resolver(slug, rotate)
        except Exception as exc:  # noqa: BLE001 - 解析失败要能兜住
            message = str(exc) or type(exc).__name__
            # 本机 DNS 失败 ≠ 上游拒绝。分开放两个计数，面板才能分别说清楚。
            local_dns = _is_local_dns(message)
            with self._lock:
                # 域名解析失败是**本机**的事，一个字节都没发到上游去：不该按
                # 「上游失败」冷却 20 秒。否则用户点一次黑屏，20 秒内再点还是
                # 同一句错误，看起来像永久坏了。解析闸门自己有 4 秒时限和 5 秒
                # 失败缓存，重试不会失控。
                #
                # soft（预热）失败一律不记账：`failures` 是面板上那个只增不减的
                # 数字，`_next_try` 会真的把目标台挡住几秒——预热是「顺手提前
                # 试一下」，不能让它的失败变成用户换台失败。
                if not soft:
                    if not local_dns:
                        self._failed[slug] = now
                        # 取票接口本身失败（不是分发到 CDN 之后 403）：4 秒内别反复敲。
                        # 比原来的 20 秒短得多。**DNS 解析失败不设退避**——那一个字节
                        # 都没发到上游，挡它只会让用户点一次黑屏、再点还是同一句错。
                        self._next_try[slug] = max(
                            self._next_try.get(slug, 0.0), now + min(self._retry_gap, 4.0)
                        )
                    self._errors[slug] = message
                    if local_dns:
                        self.dns_failures += 1
                        self.last_dns_failure_at = now
                        self.last_dns_failure_message = message
                    else:
                        self.failures += 1
                        self.last_failure_at = now
                        self.last_failure_message = message
                stale = self._cache.get(slug)
                if _BLACKOUT in message:
                    # 版权停播要按节目冷却，而不是按「秒」重试。
                    self._blackout[slug] = now + _BLACKOUT_COOLDOWN
            if stale:
                return stale[1], stale[2]
            raise RelayError(message) from exc

        if not url:
            with self._lock:
                self._failed[slug] = now
                self._errors[slug] = "解析结果为空"
            raise RelayError(f"{slug} 没有解析出可用地址")

        with self._lock:
            self._cache[slug] = (now, url, ua)
            if _is_ysp_url(url):
                # 记录这张票的主/备入口，之后 110 秒内不再向接口要票，
                # 只在两个入口之间切，按 403 触发（见 _rotate_entry / _TICKET_TTL）。
                urls = _mirror_entries(url)
                self._entries[slug] = {"urls": urls, "idx": 0, "at": now, "born": now}
                # 上一张票留下的入口冷却还在生效：新票可能又抽到那个坏节点，
                # 直接跳到没在冷却的入口，别拿它去撞一次 403。
                for nxt, item in enumerate(urls):
                    if self._entry_bad.get(item, 0.0) > now:
                        continue
                    self._entries[slug]["idx"] = nxt
                    self._cache[slug] = (now, item, ua)
                    break
            else:
                self._entries.pop(slug, None)
            self._failed.pop(slug, None)
            self._errors.pop(slug, None)
        return self._cache[slug][1], ua

    def forget(self, slug: str) -> None:
        """丢掉地址与清单缓存，下次请求时换新地址。"""
        with self._lock:
            self._cache.pop(slug, None)
            self._entries.pop(slug, None)
            self._windows.pop(slug, None)
            self._raw.pop(slug, None)
            self._active.pop(slug, None)
            self._stuck_note.pop(slug, None)
            self._stuck_streak.pop(slug, None)
            self._reticket_at.pop(slug, None)
            self._hits.pop(slug, None)
            self._next_try.pop(slug, None)
            self._chase_miss.pop(slug, None)
            self._chase_cool.pop(slug, None)
            self._chase_due.pop(slug, None)
            self._chase_renew_at.pop(slug, None)
            self._seg_reject.pop(slug, None)
            self._resume_chase.discard(slug)
            self._forced_at.pop(slug, None)
            self._transient_hits.pop(slug, None)
            self._retry_hits.pop(slug, None)
            self._blackout.pop(slug, None)
            self._refreshing.discard(slug)

    def _force_reticket(self, slug: str) -> None:
        """把当前这张票彻底作废：下次取地址时一定向接口要一张新的。

        为什么光「交还控制权」不够：``upstream()`` 只要手里的票没过
        ``_TICKET_TTL``（110 秒）就会继续用它。票被上游连拒之后，剩下那几十秒
        寿命全是「看起来能取、实际每一枪都 403/417」——``_sweep`` 接手也照样
        拿着这张死票去刷清单，刷一次拒一次，窗口就在这一来一回里被耗干。
        2026-12-06 现场，取清单累计失败 19 次、1264 次拿旧清单顶着，就是这条。

        只丢票，不动窗口：窗口里的分片地址是上一张票签的，CDN 上通常还在留
        存期内，播放器手里那段还能放完——先把画面保住，再去要新票。
        """
        with self._lock:
            self._cache.pop(slug, None)
            self._entries.pop(slug, None)
            self._next_try.pop(slug, None)
            self._retry_hits.pop(slug, None)
            # 票换了，之前攒的「连续被拒」不该记到下一张票头上
            self._seg_reject.pop(slug, None)
            self._forced_at[slug] = time.time()
            self._resume_chase.add(slug)

    def _note_seg_reject(self, slug: str) -> None:
        """播放器侧的分片被拒（403/417）：连拒两次就认定这张票死了。

        追片停手不等于不取片——播放器还在按窗口里的地址一片片要。所以这条
        账必须单独记，否则「追片在冷却」期间票死掉，没人发现，只能等
        ``_TICKET_TTL`` 到期，窗口 9 秒早就耗干了。
        """
        now = time.time()
        with self._lock:
            count = self._seg_reject.get(slug, 0) + 1
            self._seg_reject[slug] = count
            # 刚换过票就再等等：两次作废挨太近，等于拿换票当重试，只会让上游
            # 把这张出口记得更死（今天就是这个教训）。
            recent = now - self._forced_at.get(slug, 0.0) < _FORCE_TICKET_GAP
        if count < _SEG_REJECT_MAX or recent:
            return
        self._force_reticket(slug)
        with self._lock:
            self._chase_cool[slug] = now + _CHASE_RESUME
        self._event(slug, f"分片连续 {count} 次被拒，换一张新票重来", gap=20.0)

    def configure(
        self,
        *,
        prefetch_every: float | None = None,
        cache_bytes: int | None = None,
        mode: str | None = None,
        auto_switch: bool | None = None,
        plain_http: bool | None = None,
        relay_ysp: bool | None = None,
        ysp_ip_mode: str | None = None,
    ) -> None:
        """面板上改了参数后立刻生效，不用重启容器。

        预取间隔调小=更实时但更费上游配额；调大=省配额但换台慢半拍。
        切模式要把已缓存的清单清掉，否则播放器还会拿到旧写法。

        ``auto_switch`` 改到「开」时把连续冻住计数清掉：关着的时候可能已经
        攒了好几次冻住，一开启就立刻换线路，看着像开了就乱跳。
        """
        if prefetch_every is not None:
            self._prefetch_every = max(0.5, float(prefetch_every))
            self._fresh_age = max(_FRESH_AGE, self._prefetch_every + 2.0)
        if cache_bytes is not None:
            self._segments.resize(int(cache_bytes))
        if ysp_ip_mode is not None and str(ysp_ip_mode).strip().lower() in (
            "auto", "ipv4", "ipv6"
        ):
            wanted = str(ysp_ip_mode).strip().lower()
            if wanted != self._ysp_ip_mode:
                # 换族要换客户端：族记忆是按主机记的，留着旧的会把新设置顶回去。
                self._ysp_ip_mode = wanted
                self._ysp_http = None
        if auto_switch is not None and bool(auto_switch) != self._auto_switch:
            self._auto_switch = bool(auto_switch)
            with self._lock:
                self._stuck_streak.clear()
        if relay_ysp is not None and bool(relay_ysp) != self._relay_ysp:
            # 这一项决定清单里写的是「本机转发」还是「上游直连」，已生成的清单
            # 必须作废（窗口与原文缓存清空），否则播放器还会拿着旧写法播一整轮。
            self._relay_ysp = bool(relay_ysp)
            with self._lock:
                self._windows.clear()
                self._raw.clear()
        if plain_http is not None:
            # 只影响「下一次改写清单时写成什么 scheme」，原文缓存不用清；
            # 窗口是已按旧 scheme 改写好的分片地址，要丢掉重写。
            if bool(plain_http) != self._plain_http:
                self._plain_http = bool(plain_http)
                with self._lock:
                    self._windows.clear()
                    self._raw.clear()
        if mode is not None and mode in ("direct", "proxy") and mode != self._mode:
            self._mode = mode
            with self._lock:
                self._windows.clear()
                self._raw.clear()

    def _mark_failed(self, slug: str, message: str, *, dns: bool = False) -> None:
        """记一次失败并进入冷却。

        冷却不只是防接口被敲爆：一个频道的分片请求是并发来的，失败时若不加
        冷却，每个分片都会触发一次重新解析，几十个请求瞬间堆上去。

        **注意这里不丢地址缓存**。早先的实现顺手把地址删了，结果一次分片 403
        就会导致下一次清单请求无地址可用 → 解析又撞限流 → 返回 502 →
        播放器立刻跳到下一个频道。上游的 403 大多是 IP 级限流，换个地址也
        一样被拒，留着旧地址反而能继续用。

        403 只做「几秒级」的退避，不再整台冷却 30 秒。原因见 ``_RETRY_DELAYS``：
        画面能撑住的时间就是窗口里那几片，冷却得比它久，一定会定住。
        """
        now = time.time()
        with self._lock:
            self._failed[slug] = now
            self._errors[slug] = message
            # 本机解析失败和「上游拒绝」分开记：面板要说的是人能动手的那件事。
            if dns:
                self.dns_failures += 1
                self.last_dns_failure_at = now
                self.last_dns_failure_message = message
            else:
                self.failures += 1
                self.last_failure_at = now
                self.last_failure_message = message
            if "403" in message:
                hits = self._retry_hits.get(slug, 0)
                self._retry_hits[slug] = hits + 1
                # 退避多久，取决于「窗口里还有没有能播的分片」：
                # 有 → 短退避（几秒内接上，画面不耗干）；
                # 没有（已经超过 _STALE_MAX，分片地址全过期）→ 长退避，别续着
                # 上游的惩罚期。判定放在这里是因为只有失败时才知道窗口死没死。
                #
                # **冷启动（从来没有过窗口）不算「死」**：那种台手上一片都没有，
                # 没有画面可等，快速重试对用户更友好（点开就想播）；长退避留给
                # 「刚还在播、突然全过期」这种真正的限流信号。
                window = self._windows.get(slug)
                dead = bool(
                    window is not None
                    and window.segs
                    and now - window.at > _STALE_MAX
                )
                table = _RETRY_DELAYS_DEAD if dead else _RETRY_DELAYS
                delay = table[min(hits, len(table) - 1)]
                self._next_try[slug] = now + delay
                # 面板上那一格「出口退避」只用来告诉人「现在在等」，跟着按台
                # 的退避走；不再让它去挡别的台的同步取（那只伤及无辜）。
                self._forbidden_until = max(self._forbidden_until, now + delay)
            else:
                self._retry_hits.pop(slug, None)
                if "上游返回 0" in message:
                    # 连不上（不是被拒）：给它一个间歇，别一秒一次去撞同一个死节点。
                    # 以前 0 完全不设退避，后台刷新按 1 秒的节拍反复打，DNS 负缓存
                    # 又让它「瞬时失败」，于是变成每秒两枪的空转。DNS 那种更久一点：
                    # 解析层自己记着 15 秒的失败，早于它重试只会立刻拿到同一个结果。
                    self._next_try[slug] = max(
                        self._next_try.get(slug, 0.0), now + (12.0 if dns else 5.0)
                    )
                elif "iretcode=8" in message:
                    # 节目切换的空档：**不是**「这个台坏了」，上游自己会恢复。
                    # 播放器报错重开时会连打好几次，所以给个几秒的间歇；但绝不
                    # 用 403 那条退避（分钟级），那会把一两秒的空档变成十几秒黑屏。
                    # 逐次拉长到 15 秒封顶：真停播了也不至于每秒一枪。
                    hits = self._transient_hits.get(slug, 0) + 1
                    self._transient_hits[slug] = hits
                    self._next_try[slug] = now + min(3.0 * hits, 15.0)

    def _cool_all_forbidden(self, slug: str) -> None:
        """主备入口同时 403（且换票也没救回）：本机出口被限流，按阶梯冷却。

        和 ``_mark_failed`` 的几秒退避是两种事：那种退避是「这一枪没打中，
        过两秒再试」；这个是「出口正在被惩罚，再试只会把惩罚续下去」。实测
        被限之后连续 145 秒全是 403，中间一次没成功——继续敲等于自己把冷却
        续长。所以每次再被拒都把冷却按 ``_FORBIDDEN_SCHEDULE`` 拉长一档
        （30 秒 → 1 → 2 → 5 → 10 分钟），拿到有效清单后由 ``_fetch_raw`` 清零。
        """
        with self._lock:
            delay = _FORBIDDEN_SCHEDULE[
                min(self._forbidden_trips, len(_FORBIDDEN_SCHEDULE) - 1)
            ]
            self._forbidden_trips += 1
            until = time.time() + delay
            self._next_try[slug] = max(self._next_try.get(slug, 0.0), until)
            self._forbidden_until = max(self._forbidden_until, until)

    def stats(self) -> dict:
        """给面板看的简况。"""
        now = time.time()
        with self._lock:
            cached = {k: round(now - v[0]) for k, v in self._cache.items()}
            playlists = {k: round(now - v.at, 1) for k, v in self._windows.items()}
            playlists.update({k: round(now - v[0], 1) for k, v in self._raw.items()})
            active = sorted(self._active)
            # 最近一分钟真正打到上游的分片请求（命中缓存的不算）
            up_min = len([t for t in self._up_times if now - t <= 60.0])
            cooling = {k: round(v - now, 1) for k, v in self._next_try.items() if v > now}
            blackout = {k: round(v - now) for k, v in self._blackout.items() if v > now}
            tickets = len(self._ticket_times)
        seg = self._segments.stats()
        seg.update({"hits": self._segments.hits, "misses": self._segments.misses})
        seg.update({
            "prefetched": self.prefetched,
            "prefetch_failed": self.prefetch_failed,
            "prefetch_paused": max(0, round(self._prefetch_pause_until - time.time())),
            # 按序号追片：追回多少片、追空多少片。追回数在涨、清单刷新次数在掉，
            # 就说明这条路在干活（见 _CHASE_REFRESH 那段说明）。
            "chased": self.chased,
            "chase_failed": self.chase_failed,
        })
        return {
            "mode": self._mode,
            "cached": cached,
            "playlists": playlists,
            # 正在被观看、后台在替它预取的台
            "active": active,
            # 判断「三台到底是不是同一条流」的两个数：
            # active 数量 = 同时在播几条流；up_min = 最近一分钟打了几次上游分片。
            # 一条流约 15 次/分；三台同看一条流也应该是十几，翻三倍就说明是三路。
            "active_streams": len(active),
            "up_per_min": up_min,
            "segments": seg,
            "errors": {k: v for k, v in self._errors.items() if not _is_local_dns(v)},
            # 本机 DNS 解析失败的台。单独列出，面板据此说「本机解析异常」，
            # 而不是把它算进「上游拒绝」。
            "dns_errors": {k: v for k, v in self._errors.items() if _is_local_dns(v)},
            "failures": self.failures,
            "dns_failures": self.dns_failures,
            "stale_served": self.stale_served,
            # 最近一次失败距今多少秒（从未失败是 None）和当时的原因：
            # 面板据此区分「正在失败」和「历史累计、已经恢复」。
            "last_failure_ago": round(now - self.last_failure_at, 1) if self.last_failure_at else None,
            "last_failure": self.last_failure_message,
            "last_dns_failure_ago": (
                round(now - self.last_dns_failure_at, 1) if self.last_dns_failure_at else None
            ),
            "last_dns_failure": self.last_dns_failure_message,
            # 出口预算用光的次数：说明播放器在批量扫台，不是故障
            "throttled": self.throttled,
            # 出口被限流时，没缓存的台会被直接挡回来，面板据此提示等一下
            "blocked_for": max(0, round(self._forbidden_until - now)),
            # 按台退避（秒）：这个台刚 403，过几秒再敲。数字很小是正常的
            "cooling": cooling,
            # 版权停播冷却（秒）：官方明确回「暂停提供直播信号」
            "blackout": blackout,
            # 这一分钟已经用掉的换票额度（上限 _TICKET_BUDGET）
            "tickets": tickets,
            "ticket_budget": _TICKET_BUDGET,
            # 重新取票次数：一张票两个入口，只有票龄超过 _TICKET_TTL 或两个
            # 入口都被拒才换，正常一个台远低于 1 次/分钟。
            # 这个数远大于 1 说明有台在反复重取（或者在批量扫台）。
            "ticket_rotations": self.ticket_rotations,
            # 主/备入口切换次数：全部由 403 触发，不重新取票。
            # 有它才能分清「换票多」还是「换入口多」——后者是正常开销。
            "entry_switches": self.entry_switches,
            # 分片被拒后换备用入口救回的次数（清单侧的切换记在 entry_switches）。
            # 三台同看时这个数在涨，说明分片救援在干活而不是干等 403。
            "segment_entry_switches": self.segment_entry_switches,
            # 换台预热：实际发起的次数，以及当前知道多少个「下一个台」。
            # 预热失败不计入 failures，也不写 recent——它只是提前试试。
            "warm_runs": self.warm_runs,
            "warm_next": len(self._neighbors),
            # 最近 40 条异常事件（新的在前）。面板据此显示「刚才到底发生了什么」，
            # 不用再靠三个累计计数猜。
            "recent": [
                {"ago": round(now - at, 1), "slug": slug, "msg": msg}
                for at, slug, msg in list(self._events)[::-1]
            ],
            # 域名解析闸门的计数。取票全挂时先看这里：timeouts 一直涨就是解析
            # 卡住（不是上游 403），这时改 DNS 或重启服务才有意义。
            "dns": dns_stats(),
        }

    def _ysp_client(self) -> HttpClient:
        """取央视频清单用的客户端：地址族与取票时那条一致。

        2026-12-16 实测：清单 URL 与取票时的出口族绑定——拿 v4 的票经系统默认
        （v6）的出口去取清单仍然 403。所以 auto 模式下不能交给系统每次挑族，
        要跟 ``ysp.resolve`` 刚记下的「最近成功的族」（``ysp.preferred_family``）；
        面板固定 ipv4 / ipv6 时就用那一族。
        """
        wanted = self._ysp_ip_mode
        if wanted == "auto":
            from . import ysp

            wanted = ysp.preferred_family()
        client = self._ysp_http
        if client is None or client.ip_mode != wanted:
            client = HttpClient(
                user_agent="qqlive",
                timeout=self._timeout,
                retries=1,
                ip_mode=wanted,
            )
            self._ysp_http = client
        return client

    def _fetch(
        self, url: str, ua: str, *, timeout: float | None = None
    ) -> tuple[int, dict, bytes, str]:
        """取一个上游地址，返回 ``(状态码, 响应头, 正文, 跟随跳转后的最终地址)``。

        最终地址是必须的，不是顺手带的：运营商 IPTV 的清单本身在
        ``ztecdn.hb.chinamobile.com:6060``，302 之后才落到真正的边缘
        （``[2409:8087:...]:6610``），而清单里的分片是**相对路径**。拿原始地址
        当基准拼出来的分片地址还挂在原域名上，播放器再跟一次 302 才到 IPv6——
        没有 IPv6 的盒子在这一步就直接失败。基准必须是最终地址。
        """
        # Referer 不能省：官方 CDN 对缺 Referer 的请求更容易回 403
        headers = {"User-Agent": ua or "qqlive", "Referer": _REFERER}
        if _is_ysp_url(url):
            # 央视频必须走带「地址族记忆」的客户端，不能裸 urllib。
            #
            # 票据是按**取票时的出口族**分配节点的（v4 → dtocnc，v6 → hlsliveali）。
            # 裸 urllib 每次建连都让系统重新挑，挑到另一族就是 403，而且它不会
            # 换族重试——这就是「IPv4 看一会限流、换 IPv6 又能看一会」的真正机制：
            # 不是被限流，是票和请求不在同一条出口上。HttpClient 记住能通的族、
            # 403 时换另一族再试，正好把这一层补上。
            resp = self._ysp_client().get(
                url,
                headers=headers,
                deadline=time.monotonic() + (timeout or self._timeout),
            )
            if resp.status == 0:
                # 把原因留给上层拼进日志。键是这次真正去取的地址，取清单那条
                # 链换过入口后地址会变，所以按地址存而不是按频道存。
                self._note_fetch_error(url, resp.error)
            return resp.status, dict(resp.headers or {}), resp.body, resp.url or url
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout or self._timeout) as resp:
                return resp.status, dict(resp.headers), resp.read(), resp.geturl()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers or {}), exc.read() or b"", exc.geturl() or url
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            # IncompleteRead / BadStatusLine 属于 HTTPException，不是 OSError：
            # 上游把连接掐了（清单读到一半）就会抛它。不接住的话异常会冒出
            # _prefetch 的 except RelayError，整条后台刷新线程当场死掉。
            raise RelayError(f"上游不可达：{exc}") from exc

    def _note_fetch_error(self, url: str, note: str) -> None:
        """记下「连不上」的具体原因。表满了直接清空——它只服务于最近一次诊断。"""
        if not note:
            return
        with self._lock:
            if len(self._fetch_notes) > 64:
                self._fetch_notes.clear()
            self._fetch_notes[url] = note

    def _take_fetch_error(self, url: str) -> str:
        """取走并清掉某个地址的失败原因（一次性）。"""
        with self._lock:
            return self._fetch_notes.pop(url, "") if url else ""

    def _may_reload_ticket(self, slug: str, gap: float = 25.0) -> bool:
        """连不上之后要不要换一张新票：同一个台 ``gap`` 秒内只换一次。

        换票是这条链上最贵的一步——要调取票接口，还要一直试到一张真能取到
        清单的地址。而「连不上」很可能是整条出口在抽风，不限速就会变成每
        十几秒换一张票，把取票接口先敲出风控（那是我们自己造的故障）。
        """
        now = time.time()
        with self._lock:
            if now - self._cold_reticket.get(slug, 0.0) < gap:
                return False
            self._cold_reticket[slug] = now
        return True

    def _fetch_with_entry_failover(
        self, slug: str, url: str, ua: str
    ) -> tuple[int, dict, bytes, str]:
        """取一片；央视频被拒 / 连不上时换同一张票的镜像入口重取一次。

        清单路径 403 有 ``_rotate_entry`` 换备用入口（同一 token、实测立刻
        200），但分片以前只原址等 0.25 秒重试——入口到期后原址还是 403，
        播放器拿到错误就卡住。这里把 host 换成 ``_mirror_entries`` 推导的
        镜像入口重取一次，**只救当前这一片**。

        **绝不碰全局入口状态**（2026-11-27 回归）：早先这里顺手调用了
        ``_rotate_entry``，想「把清单入口也切走免得下一片再撞」。但入口已在
        备用（最后一个）时，``_rotate_entry`` 会先把它标坏 60 秒、再发现没有
        下一个可选而返回 False——主备同时进冷却，清单侧只能换票，新票重演
        一遍，实测 26 秒内换了 3 次票、窗口反复重建，播放器卡在同一片循环。
        镜像重取实测成功率 100%，不碰入口状态就能断掉这条换票风暴链。
        清单侧自己的 403 轮换照常走，和分片互不干扰。非央视频保持原行为。
        """
        status, headers, body, final = self._fetch(url, ua, timeout=self._seg_timeout)
        if status == 0:
            # 分片也一样：连接层失败立刻原址再试一次。分片失败会直接变成播放器
            # 那边的解码错误 / 重缓冲，代价比多打一个请求大得多。只重试一次，
            # 两次都 0 说明这条路真的不通，交给上层报错。
            status, headers, body, final = self._fetch(url, ua, timeout=self._seg_timeout)
        if not _is_ysp_url(url) or (status not in _GONE and status != 0):
            return status, headers, body, final
        # 走到这里：要么被拒（401/403/404/410/417），要么根本连不上（0）。
        # 「连不上」也换镜像入口试一次——节点对本机是死的时候，另一个入口
        # 常常是通的，而分片失败在播放器那边就是直接重缓冲。只救这一片。

        alt = next((m for m in _mirror_entries(url) if m != url), "")
        if alt:
            was_cold = status == 0
            status, headers, body, final = self._fetch(alt, ua, timeout=self._seg_timeout)
            if status == 200 and body:
                with self._lock:
                    self.segment_entry_switches += 1
                self._event(slug, "分片连不上，换备用入口取回" if was_cold else "分片被拒，换备用入口取回")
                return status, headers, body, final
        # 备用也救不回：保留原来的偶发重试（入口刚刷新时会撞一次）
        time.sleep(_RETRY_PAUSE)
        return self._fetch(url, ua, timeout=self._seg_timeout)

    # ---------------- 改写 ----------------
    def wrap(self, slug: str, url: str, prefix: str = "") -> str:
        """把上游地址换成本机的转发地址（仅 proxy 模式）。

        ``prefix`` 是这次的对外地址（比如 ``http://192.168.1.10:9797``）。
        给全路径而不是 ``/relay/...``：少数播放器不按清单地址解析相对路径，
        拿到相对地址就直接报「格式不支持」。
        """
        return f"{prefix}/relay/{urllib.parse.quote(slug)}/p/{encode(url)}"

    def target(self, slug: str, url: str, prefix: str = "") -> str:
        """这一行最终写给播放器的地址。

        direct 模式给上游绝对地址（分片由播放器直连 CDN）；proxy 模式换成
        ``/relay/...``，由本机转手。

        三类地址即使 direct 也强制转手：

        * **央视频**（``relay_ysp``，默认开）。2026-11-26 用户四端实测：分片直连
          立刻被拒、卡死；改经本机转发就稳。差别不在播放器，而在「谁能换地址
          族」——同一个分片地址 v4 能取、v6 回 403，本机这一层有族记忆和 403
          换族，播放器只按系统偏好建连，落错族就一路 403。转发是唯一能纠正它
          的地方，所以默认不让播放器直连。
        * **上游落在 IPv6 上的**。运营商 IPTV 的直播边缘只下发 IPv6 单播地址
          （实测移动湖北：强制 IPv4 取清单，302 还是往 ``[2409:8087:...]`` 跳），
          而电视盒子、老播放器一大半没有 IPv6——原样写进清单就报「格式不支持」。
        * **咪咕**。最终节点清单不带 CORS 头且是 http，浏览器 hls.js 直连会被拦
          （VLC 也常取不到）；走 /relay/ 同源下发可绕开 CORS 和混合内容。
        """
        try:
            host = (urllib.parse.urlsplit(url).hostname or "").lower()
        except ValueError:
            host = ""
        is_migu = host.endswith("miguvideo.com")
        is_ysp = bool(host) and host.endswith(_PLAIN_SUFFIX) and self._relay_ysp
        if (
            self._mode == "direct"
            and not _ipv6_host(url)
            and not is_migu
            and not is_ysp
        ):
            return self._plain(url, prefix)
        return self.wrap(slug, url, prefix)

    def _plain(self, url: str, prefix: str = "") -> str:
        """直连地址的必要降级：央视频分片改走 http，绕开盒子的 TLS 栈。

        只有同时满足三个条件才降级，任一不满足都原样返回 https：

        * 开关打开（``self._plain_http``，面板可关，CDN 以后关掉 http 时用）；
        * 主机落在 ``_PLAIN_SUFFIX``（目前只有央视频 CDN）；
        * 面板自身是 http——https 面板里往 http 分片发请求会被浏览器按混合内容
          直接拦掉，那种部署必须保留 https。
        """
        if not self._plain_http:
            return url
        if (prefix or "").strip().lower().startswith("https://"):
            return url
        try:
            parts = urllib.parse.urlsplit(url)
        except ValueError:
            return url
        if parts.scheme != "https":
            return url
        host = (parts.hostname or "").lower()
        if not host.endswith(_PLAIN_SUFFIX):
            return url
        return urllib.parse.urlunsplit(("http", parts.netloc, parts.path, parts.query, parts.fragment))

    def _rewrite(self, text: str, base: str, slug: str, prefix: str = "") -> str:
        out: list[str] = []
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                out.append(line)
                continue
            if stripped.startswith("#"):
                out.append(
                    _URI_ATTR.sub(
                        lambda m: f'URI="{self.target(slug, urllib.parse.urljoin(base, m.group(1)), prefix)}"',
                        line,
                    )
                )
            else:
                out.append(self.target(slug, urllib.parse.urljoin(base, stripped), prefix))
        return "\n".join(out) + "\n"

    # ---------------- 对外 ----------------
    def playlist(self, slug: str, prefix: str = "") -> str:
        """返回改写后的 m3u8 文本（只要正文）。"""
        return self.playlist_info(slug, prefix)[0]

    def _window_ttl(self, window: "_Window") -> float:
        """这份窗口算「新鲜」的最长年龄（秒）。

        ``_fresh_age`` 是按「预取间隔 + 2」定的（默认 5 → 7 秒；面板调到 10 就
        是 12 秒），它假设窗口里的内容至少能播这么久。这个假设对多数台成立
        （一片 4~5 秒、清单 3 片 = 14~15 秒），但对**片长只有 3 秒的台**不成立：
        清单 3 片只有 9 秒，12 秒的「新鲜期」比内容本身还长——播放器 9 秒就播完，
        再请求时拿到的还是同一份，``MEDIA-SEQUENCE`` 不动，于是把同 3 片反复播。

        所以新鲜期不能超过「窗口能播多久」的 80%：剩下的 20% 留给刷新往返与上游偶发跳片。
        CCTV-6 9 秒 → 7.2 秒就该去要新的；普通台 15 秒 → 12 秒，行为与以前一致
        ``_fresh_age``，行为与以前完全一致。窗口攒到 9 片（27 秒）后同样回到
        ``_fresh_age``。
        """
        cover = sum(seg[0] for seg in window.segs if seg[0] > 0)
        if cover <= 0:
            return self._fresh_age
        return min(self._fresh_age, cover * 0.8)

    def playlist_info(self, slug: str, prefix: str = "") -> tuple[str, bool, int]:
        """返回 ``(清单正文, 是不是旧的那份, 首个分片序号)``。

        播放器每 2~5 秒就要一次清单，这个请求**必须立刻有响应**，绝不能陪着等
        上游——等的那几秒正好是画面断粮的几秒。所以这里的原则是：

        **永远先把手里最新的那份发出去，刷新交给后台。**

        - 窗口是「预取间隔 + 2 秒」（默认 7 秒）内的 → 直接发，等于贴着直播边缘；
          上游 5 秒滚一片，这个新鲜度刚好，不会把已经滚过去的片发给播放器；
        - 略旧但在 ``_STALE_MAX``（30 秒）内 → 也发，标记成「旧的那份」，
          **同时开一个后台线程去补一份新的**。上游一时抽风时这是唯一能让画面
          继续的手段：官方 CDN 留 11 片约 55 秒，30 秒内的片播放器还取得到；
        - 只有冷启动（手上什么都没有）才同步去取。

        **绝不把清单正文按取票有效期缓存**：官方媒体清单只有 3 片、约 16 秒，
        缓存正文等于让播放器在整个缓存期内反复拿到同一批分片——播完这十几秒就
        没有下一片，画面定住；而且那批分片早已被 CDN 回收，重取只会 403。

        另外「在播」是判断出来的（见 ``_note_hit``）：只有真有播放器在轮询的台
        才值得为它开后台刷新。扫台式的每台碰一次不算。
        """
        now = time.time()
        self._note_hit(slug)
        with self._lock:
            window = self._windows.get(slug)
            raw = self._raw.get(slug)
            backing_off = now < self._next_try.get(slug, 0.0)
        self._ensure_ticker()

        # 新鲜的：直接发。
        # 「新鲜」不能只看多久之前取的，还要看**窗口里还剩多少能播**。
        # CCTV-6 一片 3 秒、清单只给 3 片（9 秒），而 fresh_age 是 12 秒：
        # 播完 9 秒后代码仍判定新鲜，继续下发同一份，MEDIA-SEQUENCE 一动不动，
        # 播放器就把同 3 片反复播。按覆盖时长收一次：留 30% 余量给刷新往返。
        if window is not None and window.segs and now - window.at <= self._window_ttl(window):
            return self._rewrite(window.text(), "", slug, prefix), False, window.first_out
        if raw is not None and now - raw[0] <= self._fresh_age:
            return self._rewrite(raw[1], raw[2], slug, prefix), False, raw[3]

        # 略旧的：还发得出去就先发，别让播放器等。上游留 11 片（约 55 秒），
        # 30 秒内的地址播放器取得到；再旧就得同步换一次了，否则发出去也是死链。
        if window is not None and window.segs:
            age = now - window.at
        elif raw is not None:
            age = now - raw[0]
        else:
            age = float("inf")
        #
        # **发的同时必须在后台补一份新的**。只发不取是个很隐蔽的坑：窗口一旦
        # 过了「新鲜」线而预取又没跟上（后台预取判定这个台没人在看、或者配额
        # 正被批量扫台吃掉），这里就会一直把同一份 3 片清单发给播放器——播完
        # 这十几秒画面定住，下一次请求拿到的还是同一份，序号一动不动。
        if age <= _STALE_MAX:
            cached = self._cached(slug, prefix, stale=True)
            if cached:
                self.stale_served += 1
                self._refresh_async(slug)
                return cached

        # 退避期间：上游正被限流，同步去取基本会被 403，反而让播放器卡在等
        # 上游的几秒上。先把手里的继续发给播放器，让画面接着播。
        if backing_off:
            cached = self._cached(slug, prefix, stale=True)
            if cached:
                self.stale_served += 1
                return cached

        # 手上没得读、或者旧到没意义：同步取一次。
        # 从没成功过的台多等一会儿，让它排上队；有旧数据的台别等太久。
        wait = 4.0 if (window or raw) else 15.0
        if not self._take_token(wait):
            self.throttled += 1
            cached = self._cached(slug, prefix)
            if cached:
                self.stale_served += 1
                return cached
            raise RelayError("正在批量请求频道，稍后自动恢复")

        try:
            text, base = self._fetch_raw(slug)
        except RelayError:
            cached = self._cached(slug, prefix)
            if cached:
                self.stale_served += 1
                return cached
            raise

        self._absorb(slug, text, base)
        ready = self._cached(slug, prefix, stale=False)
        if ready is None:
            raise RelayError("清单里没有分片")
        return ready

    def _refresh_async(self, slug: str) -> None:
        """后台补一份新清单，调用方立刻返回。

        播放器正在等这一份清单，绝不能陪它一起等上游。同一个台同一时刻只允许
        一个补货线程在跑（``_refreshing`` 占位），否则播放器的重试加上并发请求
        会同时开好几个线程去打同一个接口。
        """
        with self._lock:
            if slug in self._refreshing:
                return
            self._refreshing.add(slug)

        def run() -> None:
            try:
                self._prefetch(slug)
            except Exception:  # noqa: BLE001 - 后台补货失败不能影响播放
                pass
            finally:
                with self._lock:
                    self._refreshing.discard(slug)

        threading.Thread(target=run, name=f"hd-iptv-refresh-{slug}", daemon=True).start()

    def _cached(
        self, slug: str, prefix: str, *, stale: bool = True
    ) -> tuple[str, bool, int] | None:
        """把缓存里的那一份改写出来；什么都没有、或者旧到没意义就返回 None。

        ``_STALE_MAX`` 是硬上限：再旧的清单一来播放器取不到片（官方 CDN 只留
        11 片约 55 秒），二来内容早就不是现在播的了，发出去只会让人以为还在播。
        到点就老实报错，让播放器自己重试或者换台。
        """
        now = time.time()
        with self._lock:
            window = self._windows.get(slug)
            raw = self._raw.get(slug)
        if window is not None and window.segs:
            if now - window.at > _STALE_MAX:
                # 分片已经全过期（超出 CDN 留存，取哪片都 404）。这里**不再发
                # 一份「每一片都取不到」的清单**——那正是「卡在同一个片段反复
                # 重播」的剧本：播放器取片失败 → 报错重开 → 又要清单 → 我们
                # 再发同一份死清单 → 回到同一位置。改发只剩最后一片的那份，
                # 播放器播完就安静等，不再触发 onError 重开，上游的请求频率
                # 也就从「跟着播放器重开走」回到我们自己的退避节奏。
                with self._lock:
                    window.shrink_to_last()
                return self._rewrite(window.text(), "", slug, prefix), True, window.first_out
            return self._rewrite(window.text(), "", slug, prefix), stale, window.first_out
        if raw is not None:
            if now - raw[0] > _STALE_MAX:
                return None
            return self._rewrite(raw[1], raw[2], slug, prefix), stale, raw[3]
        return None

    def last_known(self, slug: str, prefix: str = "") -> tuple[str, bool, int] | None:
        """最后一份清单，**不设年龄上限**。给 HTTP 层兜底用。

        为什么要有这个东西：清单请求返回 5xx 会让 ExoPlayer 抛
        PlaybackException（重试 5 次后停住，App 不重开就永远不动）、让 libVLC
        直接放弃这个流——两者都不会回来问第二次。而返回一份旧清单，播放器顶多
        是「取分片 404、过几秒再来问清单」，只要轮询链不断，上游一恢复就自动接上。

        分片全都过期时画面当然还是不动，但「不动」和「死掉」的区别就在下一次
        清单请求还发不发得出去。
        """
        with self._lock:
            window = self._windows.get(slug)
            raw = self._raw.get(slug)
            if window is not None and window.segs and time.time() - window.at > _STALE_MAX:
                # 和 _cached 同一个理由：死清单只留最后一片，别让播放器在
                # 「取片失败→重开→再取同一份」里绕圈。
                window.shrink_to_last()
        if window is not None and window.segs:
            return self._rewrite(window.text(), "", slug, prefix), True, window.first_out
        if raw is not None:
            return self._rewrite(raw[1], raw[2], slug, prefix), True, raw[3]
        return None

    def _absorb(self, slug: str, text: str, base: str) -> None:
        """把一份上游清单并进缓存：能拼窗口的拼窗口，拼不了就存原文。"""
        now = time.time()
        parsed = _parse_media(text, base)
        with self._lock:
            if parsed is None:
                self._raw[slug] = (now, text, base, self._seq_of(text))
                self._windows.pop(slug, None)
                return
            head, seq, segs = parsed
            self._raw.pop(slug, None)
            window = self._windows.get(slug)
            if window is None:
                window = _Window()
                self._windows[slug] = window
            moved = window.feed(head, seq, segs, now)
            # 取到了就清零：退避次数只统计「连续」失败，恢复后立刻回到 2 秒起。
            self._retry_hits.pop(slug, None)
            self._next_try.pop(slug, None)
            # 新清单能并进来，说明上游确实在往前走，追片的失手计数作废重来。
            self._chase_miss.pop(slug, None)
            self._transient_hits.pop(slug, None)
            # 刚拿到一份上游清单 = 窗口已经站在最新位置上，追片时刻表跟着重新
            # 对齐。不对齐的话，冷却/断流之后恢复时会「欠」一大笔账，一口气补追
            # 一堆 CDN 上根本没有的序号，反而把自己打进追片冷却。
            self._chase_due[slug] = now + max(1.0, window.target or 3.0)
            # 票已经刷新过了，续票节流清掉：下一次到 45 秒该排就排。
            self._chase_renew_at.pop(slug, None)
            # 因「票被拒」作废过票据的台：新票并进来这一刻就解除追片冷却。
            # 窗口只有 9 秒内容，那十几秒冷却等不起——票已经是新的了，追片
            # 立刻接管才能把窗口重新养起来。
            if slug in self._resume_chase:
                self._resume_chase.discard(slug)
                self._chase_cool.pop(slug, None)
        if not moved:
            self._note_frozen(slug, window, now)
        else:
            # 又开始往前滚了，连续冻住计数清零：下次再冻住要从「换票重取」重新
            # 开始数，不能直接跳到换线路。
            with self._lock:
                self._stuck_streak.pop(slug, None)

    def _note_frozen(self, slug: str, window: "_Window", now: float) -> None:
        """上游迟迟不往前滚时写一条运行日志，30 秒最多一条。"""
        if not window.segs:
            return
        idle = now - window.moved_at
        if idle < window.frozen_after:
            return
        with self._lock:
            last = self._stuck_note.get(slug, 0.0)
            if now - last < 30.0:
                return
            self._stuck_note[slug] = now
        last_seq = window.seq0 + len(window.segs) - 1
        self._event(slug, f"清单停在分片 {last_seq}，{int(idle)} 秒没往前滚", gap=30.0)

    # ---------------- 后台预取 ----------------
    def _ensure_ticker(self) -> None:
        if not self._warm:
            return
        with self._lock:
            if self._ticker is not None:
                return
            ticker = threading.Thread(target=self._tick, name="hd-iptv-relay", daemon=True)
            self._ticker = ticker
        ticker.start()

    def _tick(self) -> None:
        while True:
            time.sleep(1.0)
            try:
                self._sweep()
            except Exception:  # noqa: BLE001 - 后台线程不能因为一次异常就没掉
                pass

    def _sweep(self) -> None:
        """给「还在被观看」的台补一次新清单。

        只照顾活跃频道：几十个台一起刷新等于自己把出口 IP 敲到 403，那才是
        真正让人卡的元凶。
        """
        now = time.time()
        with self._lock:
            for slug in [s for s, t in self._active.items() if now - t > _ACTIVE_FOR]:
                self._active.pop(slug, None)
            # 入口冷却到期就删。不清的话这张表会跟着换过的票一直长。
            for url, until in list(self._entry_bad.items()):
                if until <= now:
                    self._entry_bad.pop(url, None)
            for cooled, until in list(self._chase_cool.items()):
                if until <= now:
                    self._chase_cool.pop(cooled, None)
            due = []
            chase = []
            for slug in self._active:
                window = self._windows.get(slug)
                raw = self._raw.get(slug)
                if window is not None:
                    last = window.at
                elif raw is not None:
                    last = raw[0]
                else:
                    last = 0.0
                # 追片优先。这个台只要还归追片管，就**完全不排清单刷新**——
                # 清单刷新才是换票和 403 的来源，追片能顶住就别去刷。（票约 110
                # 秒过期，``_chase_owns`` 会在「太久没真正见过上游清单」时主动
                # 交还控制权，让下面这段刷一次续票。）
                if self._chase_owns(slug, window, now):
                    chase.append(slug)
                    # 追片归它管**不等于**不用续票：票约 110 秒过期，到点顺手
                    # 要一份新清单。这一枪失败也只是没中，追片继续顶着——以前
                    # 「到点就让路」的写法会让续票失败直接演变成两边一起停摆，
                    # 窗口 27 秒播完就卡（见 _CHASE_STOP）。
                    if (
                        now - window.fed_at >= _CHASE_REFRESH
                        and now >= self._chase_renew_at.get(slug, 0.0)
                    ):
                        self._chase_renew_at[slug] = now + _CHASE_RENEW_GAP
                        due.append(slug)
                    continue
                # 刷新间隔要保证「这次刷新滚过的片数 ≤ 窗口现有片数 - 1」，
                # 否则新清单的起始序号会越过窗口末尾，中间缺的那片补不回来
                # （CCTV-6 没有 SEGMENT_RANGE 标签，_bridge 直接失效），只能整窗
                # 重建、序号跳一段。一片 3 秒、清单 3 片的 CCTV-6 因此只能约
                # 6 秒刷一次；普通台一片 5 秒、3 片 → 10 秒，与配置一致，不受影响。
                # 窗口攒到 9 片后回到 ``_prefetch_every``。
                gap = self._prefetch_every
                if window is not None and window.segs:
                    step = window.target if window.target > 0 else 0.0
                    if step > 0:
                        gap = min(gap, max(1.0, step * (len(window.segs) - 1)))
                if now - last >= gap:
                    due.append(slug)
        for slug in chase:
            self._ensure_chase_loop(slug)
        for slug in due:
            self._prefetch(slug)

        # 换台预热：到点、且触发台**还在被看**才真的去取。触发台已经没人看了
        # （换走之后没回来），这次预热就没有对象，白花一次出口配额。
        with self._lock:
            ready = []
            for target, (due_at, source) in list(self._warm_due.items()):
                if due_at > now:
                    continue
                self._warm_due.pop(target, None)
                if now - self._active.get(source, 0.0) <= _ACTIVE_FOR:
                    ready.append(target)
        for target in ready:
            self.warm_async(target)

    def _prefetch(self, slug: str) -> None:
        """替正在观看的播放器去上游要一份新清单。所有调用方都不用等它。"""
        # 退避只挡这个台，而且只有几秒（见 _RETRY_DELAYS）。以前这里用的是
        # 「整条出口退避」，一个台被拒就把所有台的后台刷新一起停掉——那正是
        # 一个人换台失败、全家跟着卡的原因。
        with self._lock:
            backing_off = time.time() < self._next_try.get(slug, 0.0)
        if backing_off:
            return
        if not self._take_token(0):
            self.throttled += 1
            return

        now = time.time()
        with self._lock:
            window = self._windows.get(slug)
            has_window = window is not None and bool(window.segs)
            idle = now - window.moved_at if has_window and window is not None else 0.0
            # 冻住阈值跟着「一片多长」走：运营商官方源常常 10 秒一片，写死 10 秒
            # 等于拿滚动周期当阈值，必然误判成冻住并反复换线路。
            frozen_after = window.frozen_after if has_window and window is not None else _FROZEN_AFTER
            last_reticket = self._reticket_at.get(slug, 0.0)

        # 序号超过「两片 + 5 秒」没滚，基本就是这张票据冻住了，换一张重取。
        fresh = idle >= frozen_after and now - last_reticket >= frozen_after
        rotate = False
        if fresh:
            with self._lock:
                self._reticket_at[slug] = now
                streak = self._stuck_streak.get(slug, 0) + 1
                self._stuck_streak[slug] = streak
            # 第一次冻住只换票重取同一条线路：10 秒一片的源，滚动周期本来就
            # 贴着判定阈值，一次没滚不等于这条路坏了。**连续两次**才换线路。
            # 以前一次就换，换过去窗口又从零开始攒，十秒后再「冻住」再换回来，
            # 播放器看到的就是一直在换源、画面一卡一卡。
            rotate = streak >= 2
        try:
            text, base = self._fetch_raw(slug, fresh=fresh, rotate=rotate)
        except RelayError:
            return
        self._absorb(slug, text, base)

    # ---------------- 按序号主动追片 ----------------
    def _chase_owns(self, slug: str, window, now: float) -> bool:
        """这个台现在归追片管吗。调用方必须持有 ``self._lock``。

        「归追片管」是一句承诺：只要为真，``_sweep`` 就不再给这个台排清单刷新，
        由追片线程按每片一片的节奏往前接。所以每条退出条件都要保守——拿不准就
        交还控制权，走原来的清单刷新。
        """
        if not self._chase_on or not self._relay_ysp:
            return False
        if window is None or not window.segs:
            return False
        if self._chase_cool.get(slug, 0.0) > now:
            return False
        # 只有央视频的分片是本机转发（见 target()），追回来才有播放器会命中缓存。
        # 别的源即使有序号可猜，追回来也只是白烧出口带宽。
        if not _is_ysp_url(window.segs[-1][1]):
            return False
        if window.chase_next() is None:
            return False
        # 票大约 110 秒过期，追片是拿旧地址换序号，撑不到那么久。所以超过
        # ``_CHASE_STOP`` 就主动让路，让 _sweep 去刷一次续票。
        #
        # 硬停线**不能**等于续票点（_CHASE_REFRESH）：那会让「续票失败」直接
        # 变成「追片也停」，窗口 27 秒播完就卡（见 _CHASE_STOP 注释）。
        return now - window.fed_at < _CHASE_STOP

    def _ensure_chase_loop(self, slug: str) -> None:
        """给一个在播的台起追片线程（已经有了就不管）。"""
        with self._chase_lock:
            th = self._chase_threads.get(slug)
            if th is not None and th.is_alive():
                return
            th = threading.Thread(
                target=self._chase_loop, args=(slug,),
                name=f"hd-iptv-chase-{slug}", daemon=True,
            )
            self._chase_threads[slug] = th
        th.start()

    def _chase_loop(self, slug: str) -> None:
        """一个台一条追片线程：按绝对时刻表一片一片往前接。

        **为什么不让 1 秒节拍的后台轮询来追**：一片只有 3 秒，轮询的量化误差
        平均 0.5 秒/片，追片会稳定慢到 3.8 秒一片——窗口于是越来越落后，每
        45 秒刷一次清单时就只能整窗重建、跳一片。实测 119 秒只推进 33 片
        （理论 40 片）。这里自己 sleep 到点，误差是毫秒级。
        """
        try:
            while True:
                now = time.time()
                with self._lock:
                    window = self._windows.get(slug)
                    active = now - self._active.get(slug, 0.0) <= _ACTIVE_FOR
                    owns = active and self._chase_owns(slug, window, now)
                    due = self._chase_due.get(slug, 0.0)
                if not owns:
                    return
                wait = due - time.time()
                if wait > 0:
                    # 上限 1 秒：台一停播就及时退出，别让线程挂着空转。
                    time.sleep(min(wait, 1.0))
                    continue
                try:
                    self._chase_one(slug)
                except Exception:  # noqa: BLE001 - 追片出差错绝不能影响播放
                    self.chase_failed += 1
                    time.sleep(0.5)
        finally:
            with self._chase_lock:
                if self._chase_threads.get(slug) is threading.current_thread():
                    self._chase_threads.pop(slug, None)

    def _chase_one(self, slug: str) -> None:
        """追片入口：落后就一口气补几片（见 _CHASE_BURST）。"""
        for _ in range(_CHASE_BURST):
            if not self._chase_step(slug):
                return

    def _chase_step(self, slug: str) -> bool:
        """追一片，返回「时间表上还欠着就不用停」。

        成功之后 ``_chase_due`` **往前挪一片**而不是挪到「现在」——这是误差不
        累积的关键。后台是 1 秒节拍、一片只有 3 秒，把 due 设成 ``now + each``
        的话，每次都会比上一片晚一点点，一百片下来就落后大半分钟。
        """
        with self._lock:
            window = self._windows.get(slug)
            if window is None:
                return False
            plan = window.chase_next()
        if plan is None:
            return False
        number, proto, each = plan
        if self._chase_due.get(slug, 0.0) <= 0.0:
            # 第一次追这个台：最后一片刚拿到，下一片要等一片的时长。
            self._chase_due[slug] = time.time() + each
            return False
        url = re.sub(r"-\d+\.ts", f"-{number}.ts", proto, count=1)
        if url == proto:
            return False
        try:
            _, ua = self.upstream(slug)
        except RelayError:
            ua = "qqlive"
        started = time.time()
        self._up_times.append(started)
        # 只打一发：不走镜像入口、不重试。追不到多半是那片还没生成，多打两个
        # 请求既没用又会把出口敲热。用短超时，别让它占着追片的节奏。
        status, headers, body, _final = self._fetch(
            url, ua, timeout=min(self._seg_timeout, 6.0)
        )
        now = time.time()
        if status == 200 and body:
            ctype = headers.get("Content-Type") or _guess_type(url)
            self._segments.put(url, ctype, body)
            with self._lock:
                ok = window.append_chased(proto, url, each, now)
                if ok:
                    self.chased += 1
                    self._chase_miss.pop(slug, None)
                    self._chase_cool.pop(slug, None)
                    self._chase_due[slug] = self._chase_due.get(slug, started) + each
                hung = self._chase_due.get(slug, now) <= now
            if not ok:
                return False
            # 时间表上还欠着（feed 一次滚过好几片、或者刚才晚了一拍）就继续追，
            # 追上就自然停——追到 CDN 还没生成的那片会 404，那本身就是边界信号。
            return hung
        self.chase_failed += 1
        # 「被上游拒」和「这片还没生成」要分开算。前者是票死了，顶下去只是
        # 多烧两枪；后者是正常边界，连丢三次才值得停手（见 _CHASE_REJECT_MAX）。
        rejected = status in _REJECT or status == 0
        with self._lock:
            miss = self._chase_miss.get(slug, 0) + 1
            self._chase_miss[slug] = miss
            # 追不到：把时间表推后一点再来，别原地连打。
            self._chase_due[slug] = now + max(1.0, each * 0.9)
            if miss >= (_CHASE_REJECT_MAX if rejected else _CHASE_MISS_MAX):
                self._chase_miss.pop(slug, None)
                self._chase_cool[slug] = now + (_CHASE_RESUME if rejected else _CHASE_COOLDOWN)
                give_up = True
            else:
                give_up = False
        if give_up:
            if rejected:
                # 交还控制权**不够**：不把这张票作废，_sweep 接手后还是拿它刷，
                # 刷一次拒一次（2026-12-06 那条「取清单失败 19 次」就是这么来的）。
                self._force_reticket(slug)
                self._event(slug, f"追片被拒（{status}），换一张新票重来", gap=20.0)
            else:
                # 连追几次都追不到：多半是序号不再是「加一」了（节目切换、编码器
                # 重启）。停一分钟，这期间老老实实刷清单，别在这儿空转。
                self._event(slug, "按序号追片连续追不到，改回刷清单", gap=60.0)
        return False

    @staticmethod
    def _seq_of(text: str) -> int:
        """清单里滚到第几片；没有这个标签（主清单）返回 -1。"""
        match = _SEQ_LINE.search(text or "")
        return int(match.group(1)) if match else -1

    def attach_log(self, notify) -> None:
        """接上一个日志出口，把「清单冻住了」这类事写进面板的运行日志。"""
        self._notify = notify

    def _note(self, message: str) -> None:
        notify = getattr(self, "_notify", None)
        if notify:
            try:
                notify(message)
            except Exception:  # noqa: BLE001 - 记日志不能反过来搞崩播放
                pass

    def _event(self, slug: str, message: str, gap: float = 10.0) -> None:
        """记一条诊断事件：进「最近事件」环形缓冲，同时写到运行日志。

        只放**真的需要人看**的事（取不到清单、窗口冻住、换线路），不要放每次
        取票成功这种噪声——四十条的位置很快就被淹掉了。

        ``gap`` 秒内同一个台的同一条消息只记一次：403 是每十秒一次的正常开销，
        不限流的话四十条缓冲三分钟就被它冲干净，反而看不到真正的问题。
        """
        now = time.time()
        with self._lock:
            if self._events:
                at, last_slug, last_msg = self._events[-1]
                if last_slug == slug and last_msg == message and now - at < gap:
                    return
            self._events.append((now, slug, message))
        self._note(f"[{slug}] {message}")

    def _fetch_raw(
        self, slug: str, *, fresh: bool = False, rotate: bool = False, soft: bool = False
    ) -> tuple[str, str]:
        """去上游取一份**原始**清单，连它的基准地址一起返回。

        为什么不在这里顺手改写：同一个台可能同时被内网和外网访问，改写结果
        依赖对外地址；存原文、发的时候再改写，一份缓存就够所有人用。

        ``soft=True``（预热）：被拒不重试、失败不记账。预热的目的是「省下一次
        换台的等待」，多花 1 秒重试反而比不预热更慢。
        """
        # 这个台刚被拒：退避期内一枪不打上游。``upstream()`` 在有旧地址时会
        # 「照旧返回」，光靠它挡不住——请求照样会打到上游再被拒一次，播放器的
        # 毫秒级重试叠上来就是一片 403。这里必须直接拦在取清单之前。
        with self._lock:
            cooling_channel = time.time() < self._next_try.get(slug, 0.0)
        if cooling_channel and not fresh:
            raise RelayError("本台线路暂时受限，几秒后自动重试")

        url, ua = self.upstream(slug, fresh=fresh, rotate=rotate, soft=soft)
        status, _, body, final = self._fetch(url, ua)
        ysp_url = _is_ysp_url(url)

        def _lost(s: int, b: bytes) -> bool:
            """这一枪是不是白打了：被拒、连不上，或者 200 但正文是空的。

            第三种（200 空正文）以前既不算成功也不重试，直接记一次失败就返回。
            实测央视频的 CDN 在切节点 / 回源没拿到内容时会回一个 200 空包，
            再要一次往往就有——不重试等于白等一整轮刷新。
            """
            return s in _GONE or s == 0 or (s == 200 and not b)

        # 状态码 0 是**连接层**失败：``_fetch`` 里 IPv4 / IPv6 两族都已经试过、
        # 都没建起来（DNS 超时、TLS 被掐、边缘节点正在切），跟 403 那种「上游
        # 明确拒了你」不是一回事。这种多数是一过性抖动，原址立刻再试一次的代价
        # 很小；不试的代价是播放器这一轮只能拿旧清单、再等两秒自己来问——用户
        # 看到的就是「断一下又好了」。重试用短超时，别让它陪着等满 8 秒。
        # 空正文同理：它是「这一枪空手而归」，不是「上游拒绝」。
        # 预热（soft）不重试：它本来就只是提前试试，失败就失败。
        if (status == 0 or (status == 200 and not body)) and not soft:
            status, _, body, final = self._fetch(url, ua, timeout=min(self._timeout, 3.0))
        if _lost(status, body) and not soft:
            # 同一个清单地址连取几次就会被 CDN 拒。**先换入口，不要急着重新取票**：
            # 央视频的主入口到期时备份入口还是 200（实测），换过去是同一个 token、
            # 不消耗取票预算、也不重新抽节点，一次就能接上。两个入口都被拒才往下走。
            if ysp_url:
                # 「连不上 / 空正文」走同一条链，但意义完全不同：票是好的，是这个
                # 节点对本机是死的。以前 0 只原地重试一次就报错，票还留在缓存里
                # 110 秒，于是每一轮刷新都撞同一个死节点——用户看到的就是「一直取
                # 清单失败、始终播不出来」，而备用入口可能是通的，压根没被试过。
                cold = status == 0 or (status == 200 and not body)
                if self._rotate_entry(
                    slug,
                    hold=_ENTRY_BLIP if cold else _ENTRY_COOLDOWN,
                    reason="连不上" if cold else "被拒",
                ):
                    url, ua = self.upstream(slug)
                    status, _, body, final = self._fetch(url, ua)
                # 主备都拒：**先换一张新票重试一次**，别急着认定出口被封。
                # 2026-11-27 实测 CCTV-6（mobilelive 节点）：主备同时 403 时，
                # 换新票拿到的地址立刻 200——那是这张票的两个入口都用旧了，不是
                # 本机被限流。以前这里直接 30 秒静默，正好把窗口里那 9 秒耗干，
                # 用户看到的就是断流 + 限流横幅反复出现。连续两次被拒（streak≥1）
                # 才认为真是出口级限流，交给下面 _cool_all_forbidden。
                if _lost(status, body):
                    with self._lock:
                        streak = self._retry_hits.get(slug, 0)
                    reload = streak < 1
                    if status == 0 or (status == 200 and not body):
                        # 连不上 / 空正文时换票要节流：重取一张票意味着重新抽节点，
                        # 抽到同一个坏节点很常见，不限制就变成「每 12 秒换一张」。
                        reload = reload and self._may_reload_ticket(slug)
                    if reload:
                        url, ua = self.upstream(slug, fresh=True)
                        status, _, body, final = self._fetch(url, ua)
            else:
                # 非央视频源：换一张票重取一次。一个台挂着好几条源时，「这条 403
                # 了」最常见的原因就是这条线路本身不行，换条路比死磕划算。
                #
                # **但连续被拒时不再重试。** 换票只对「同一张票据用旧了」有效；
                # 一旦是出口 IP 被惩罚性限流，换票也是 100% 403。这时重试的代价
                # 是三份：403 计数翻倍（面板上那个数字直接误导判断）、多烧一张换票
                # 预算、以及我们自己把惩罚期一轮轮续着。多线路的源
                # （``_resolver_rotates``）多给一次机会，因为换线路确实可能绕开
                # 某一个域名的限流。
                with self._lock:
                    streak = self._retry_hits.get(slug, 0)
                if streak < 1 or (self._resolver_rotates and streak < 2):
                    time.sleep(1.0)
                    url, ua = self.upstream(slug, fresh=True, rotate=True)
                    status, _, body, final = self._fetch(url, ua)
        if status != 200 or not body:
            # 0 的时候把真实原因捞出来：DNS 解析失败 / 建连超时 / TLS 被掐，
            # 三者要动手的地方完全不同，日志里必须写清楚。
            note = ""
            if status == 0:
                note = self._take_fetch_error(url) or self._take_fetch_error(final)
            if status == 0:
                # 括号里没有原因时也要说人话：光一个「0」看起来像程序 bug。
                message = f"上游返回 0（{note}）" if note else "上游返回 0（连不上）"
            elif not body:
                # 200 但正文是空的：CDN 刚切节点、回源没拿到时会这样。它不是
                # 「上游拒绝」，写成「上游返回 200」又像成功——两种都误导人。
                message = f"上游返回空内容（{status}）"
            else:
                message = f"上游返回 {status}"
            if not soft:
                dns = bool(note) and _is_local_dns(note)
                self._mark_failed(slug, message, dns=dns)
                if ysp_url and status in _FORBIDDEN:
                    # 主备入口都回 403：不是这张票的问题，是本机出口正被限流。
                    # 覆盖掉 _mark_failed 给的几秒退避，改成 30 秒一枪不打。
                    # 417 不算：换个入口就能过，整台冷却是过度惩罚。
                    self._cool_all_forbidden(slug)
                # 这一条是「播不出来」的直接证据：面板上看到它密集出现，就是出口
                # 真的在被拒；只有零星几条则属于正常换票开销。
                self._event(slug, f"取清单失败：{message}")
            raise RelayError(f"{message}，取不到播放清单")

        text = body.decode("utf-8", "replace")
        if "#EXTM3U" not in text:
            if not soft:
                self._mark_failed(slug, "上游返回的不是 m3u8 清单")
            raise RelayError("上游返回的不是 m3u8 清单")
        # 拿到有效清单 = 出口通了：连续 403 的阶梯计数清零，下次被拒从 30 秒起。
        with self._lock:
            self._forbidden_trips = 0
        # 基准用**跳转之后**的地址：清单里的分片多是相对路径，拿原始地址拼会把
        # 播放器又指回那个还在下发 302 的域名（运营商 IPTV 就是这样）。
        return text, final or url

    def _fetch_playlist(self, slug: str, prefix: str = "", *, fresh: bool = False) -> str:
        """取一份并改写，不经过窗口缓存。给测试和单次诊断用。"""
        text, base = self._fetch_raw(slug, fresh=fresh)
        return self._rewrite(text, base, slug, prefix)

    def resource(
        self, slug: str, token: str, range_spec: str = "", prefix: str = ""
    ) -> tuple[int, str, bytes, dict]:
        """转发一个分片 / 密钥 / 子清单。

        返回 ``(状态码, Content-Type, 内容, 额外响应头)``；``range_spec`` 是
        播放器发来的 ``Range`` 头，支持的话按它返回 206。
        """
        url = decode(token)
        if not url:
            raise RelayError("转发地址无法解析")
        if not allowed(url):
            raise RelayError("该地址不在允许中转的范围内")

        # 清单类的地址会随直播推进而变化（上面带 svrtime），不能长期缓存；
        # 分片地址一一对应固定内容，可以放心缓存。
        is_playlist_url = urllib.parse.urlsplit(url).path.lower().endswith((".m3u8", ".m3u"))
        waiter: threading.Event | None = None
        if not is_playlist_url:
            hit = self._segments.get(url)
            if hit is not None:
                self._queue_prefetch(slug, url)
                return self._slice(*hit, range_spec)
            # **同一片只向上游要一次**：两台电视同时播同一个台时，它们会几乎同时
            # 请求同一片；没有合并就会各发一次，出口瞬间 2~3 个并发请求，CDN 按
            # IP 判并发/速率直接 403——用户看到的是「加一台设备就开始跳限流」。
            # 后来的请求在这里等前一个取完，然后命中缓存。
            with self._inflight_lock:
                waiter = self._inflight.get(url)
                if waiter is None:
                    waiter = threading.Event()
                    self._inflight[url] = waiter
                    owner = True
                else:
                    owner = False
            if not owner:
                waiter.wait(self._seg_timeout + 2.0)
                hit = self._segments.get(url)
                if hit is not None:
                    self._queue_prefetch(slug, url)
                    return self._slice(*hit, range_spec)
                # 前一个请求失败了：自己再试一次（退化成原来的「各取各的」）
                waiter = None

        # slug 只用来做失效清理，未知频道也能转（分片地址自带上游签名）
        try:
            _, ua = self.upstream(slug)
        except RelayError:
            ua = "qqlive"

        try:
            self._up_times.append(time.time())
            status, headers, body, final = self._fetch_with_entry_failover(slug, url, ua)
        finally:
            if waiter is not None:
                with self._inflight_lock:
                    self._inflight.pop(url, None)
                waiter.set()
        if status in _GONE:
            self._mark_failed(slug, f"分片被拒（{status}）")
            # 404 是「这片在 CDN 上没了」，403/417 才是「票被拒」。只有后者
            # 值得作废票据重来（见 _note_seg_reject）。
            if status in _REJECT and _is_ysp_url(url):
                self._note_seg_reject(slug)
            raise RelayError(f"上游返回 {status}")
        if status != 200:
            raise RelayError(f"上游返回 {status}")
        with self._lock:
            # 取到了就是活的：连拒计数清零，别让上一张死票的账拖累这张新票。
            self._seg_reject.pop(slug, None)

        # 子清单也是 m3u8，里面的分片地址同样要换成走本机，否则播放器会
        # 拿着上游地址直连，又回到被 UA 拒绝的老问题
        if _is_playlist(url, headers, body):
            text = body.decode("utf-8", "replace")
            rewritten = self._rewrite(text, final or url, slug, prefix).encode("utf-8")
            return 200, "application/vnd.apple.mpegurl; charset=utf-8", rewritten, {}

        ctype = headers.get("Content-Type") or _guess_type(url)
        self._segments.put(url, ctype, body)
        # 替「下一片」先取好：三台设备进度错开时，谁先到谁就把后面那片备好，
        # 后来者命中缓存，上游固定 1 次/片。
        self._queue_prefetch(slug, url)
        return self._slice(ctype, body, range_spec)

    # ---------------- 分片预取 ----------------
    def _queue_prefetch(self, slug: str, url: str) -> None:
        """把「这一片的下一片」排进预取队列。

        只由客户端真实请求触发（命中缓存也算），找不到下一片就什么都不做。
        同一个地址只排一次；队列满了直接放弃——丢一片预取不影响播放，
        积压起来反而会把出口挤爆。
        """
        if not self._prefetch_on or time.time() < self._prefetch_pause_until:
            return
        window = self._windows.get(slug)
        if window is None or not window.segs:
            return
        nxt = ""
        for index, seg in enumerate(window.segs):
            if seg[1] == url:
                if index + 1 < len(window.segs):
                    nxt = window.segs[index + 1][1]
                break
        if not nxt or nxt == url:
            return
        if self._segments.peek(nxt):
            return
        queued = False
        with self._prefetch_lock:
            if nxt in self._prefetch_queued:
                return
            # 前台正在取这片 → 它马上就有了，别再排一遍
            if nxt in self._inflight:
                return
            self._prefetch_queued.add(nxt)
            try:
                self._prefetch_q.put_nowait((slug, nxt))
                queued = True
            except queue.Full:
                self._prefetch_queued.discard(nxt)
        if queued:
            self._ensure_prefetch_worker()

    def _ensure_prefetch_worker(self) -> None:
        if self._prefetch_thread is not None and self._prefetch_thread.is_alive():
            return
        with self._prefetch_lock:
            if self._prefetch_thread is not None and self._prefetch_thread.is_alive():
                return
            self._prefetch_thread = threading.Thread(
                target=self._prefetch_worker, name="relay-prefetch", daemon=True
            )
        self._prefetch_thread.start()

    def _prefetch_worker(self) -> None:
        while True:
            slug, url = self._prefetch_q.get()
            try:
                with self._prefetch_lock:
                    self._prefetch_queued.discard(url)
                if self._prefetch_on and time.time() >= self._prefetch_pause_until:
                    self._prefetch_one(slug, url)
            except Exception:                      # 预取出错不许影响播放
                self.prefetch_failed += 1
            finally:
                self._prefetch_q.task_done()

    def _prefetch_one(self, slug: str, url: str) -> None:
        """取一片放进缓存。失败只记账，不触发按台退避。"""
        if self._segments.peek(url):
            return
        waiter = threading.Event()
        with self._inflight_lock:
            if url in self._inflight:              # 前台已经在取，让它去取
                return
            self._inflight[url] = waiter
        try:
            try:
                _, ua = self.upstream(slug)
            except RelayError:
                ua = "qqlive"
            self._up_times.append(time.time())
            # 和前台分片走同一条链：被拒先换备用入口救一次。以前预取直接
            # 调裸 _fetch，撞 403 就全局停 30 秒 + 清空队列，结果三台实测
            # 预取全程 0 次——等于白开。
            status, headers, body, _final = self._fetch_with_entry_failover(slug, url, ua)
            if status in _GONE:
                # 备用入口也拒了：只跳过这一片，不牵连别的台、不清空队列。
                # 出口级 30 秒冷却仍由清单侧的 _cool_all_forbidden 统一管，
                # 这里再停一次只会让预取形同虚设。
                self.prefetch_failed += 1
                return
            if status != 200 or not body:
                self.prefetch_failed += 1
                return
            ctype = headers.get("Content-Type") or _guess_type(url)
            self._segments.put(url, ctype, body)
            self.prefetched += 1
        except Exception:
            self.prefetch_failed += 1
        finally:
            with self._inflight_lock:
                self._inflight.pop(url, None)
            waiter.set()

    def _drain_prefetch(self) -> None:
        while True:
            try:
                _slug, url = self._prefetch_q.get_nowait()
            except queue.Empty:
                return
            with self._prefetch_lock:
                self._prefetch_queued.discard(url)
            self._prefetch_q.task_done()

    @staticmethod
    def _slice(ctype: str, body: bytes, range_spec: str) -> tuple[int, str, bytes, dict]:
        if range_spec:
            span = parse_range(range_spec, len(body))
            if span is not None:
                start, end = span
                return (
                    206,
                    ctype,
                    body[start : end + 1],
                    {"Content-Range": f"bytes {start}-{end}/{len(body)}"},
                )
            if "," not in range_spec:
                # 单段范围但不可满足：如实回 416，播放器会改用整段请求
                return 416, ctype, b"", {"Content-Range": f"bytes */{len(body)}"}
            # 多段范围（极少见）不支持，直接给整段，比回 416 安全
        return 200, ctype, body, {}


def _is_playlist(url: str, headers: dict, body: bytes) -> bool:
    """判断这次转发的是清单还是分片。"""
    ctype = (headers.get("Content-Type") or "").lower()
    if "mpegurl" in ctype or "m3u" in ctype:
        return True
    if urllib.parse.urlsplit(url).path.lower().endswith((".m3u8", ".m3u")):
        return True
    return body[:7] == b"#EXTM3U"


def _guess_type(url: str) -> str:
    path = urllib.parse.urlsplit(url).path.lower()
    if path.endswith(".m3u8") or path.endswith(".m3u"):
        return "application/vnd.apple.mpegurl"
    if path.endswith(".ts"):
        return "video/mp2t"
    if path.endswith(".m4s") or path.endswith(".mp4"):
        return "video/mp4"
    if path.endswith(".aac"):
        return "audio/aac"
    if path.endswith(".key"):
        return "application/octet-stream"
    return "application/octet-stream"


__all__ = ["Relay", "RelayError", "ScanGuard", "allowed", "encode", "decode", "parse_range"]
