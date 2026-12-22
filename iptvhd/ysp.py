"""通用流媒体节目信息解析模块。

## 它是怎么工作的

部分内容平台的播放地址不会以明文直接出现在页面里，而是由播放器携带一份
**动态生成的请求参数**向信息服务接口换取。本模块只负责按公开可观察到的
接口约定，把「频道标识 + 时间戳 + 校验串」组织成请求、解析返回的 JSON，
取出其中的播放地址字段。

  1. 组装请求参数 —— 把「设备标识 + 时间戳 + 频道号 + 校验串」打包，
     做一层编码转换，得到服务端可识别的请求键值。
  2. 换取播放地址 —— 请求信息服务接口，返回 JSON，其中
     ``playurl`` 是带时效的播放地址，``backurl_list`` 是备用线路。

## 几个实测得到的结论（2026-11）

- ``defn`` 决定码率档：``fhd`` 1080P / ``shd`` 720P / ``hd`` 540P。
  返回里的 ``formats`` 会列出该频道实际提供的档位。
- 返回的 ``playurl`` 形如 ``https://{cdn}/<长token>/<cnlid>.m3u8``，
  **路径里的长 token 是取分片的目录前缀**，分片必须拼成
  ``…/<长token>/<分片名>``。用普通的相对路径解析（urljoin）会把 token
  丢掉，结果是一律 403 —— 这是接入时最容易踩的坑。
- 分片请求不需要特殊请求头。但**短时间高频请求会被拒绝（403）**，
  等一两分钟自动恢复。正常播放节奏（每 5 秒一片）不会触发。
- 部分频道会被平台限流为「应版权方要求，暂停提供直播信号」（iretcode=12），
  这是平台授权问题，不是解析失败，无法绕过。

## 边界

播放地址有时效（返回里 ``vkey_renew_interval`` 给的是 4 小时），所以产物需要
定时刷新。接口或请求约定一改，这里就要跟着改——这是此类动态地址的固有成本。
"""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import threading
import time
import uuid
from urllib.parse import urlencode, urlsplit, urlunsplit

from .net import HttpClient

# --------------------------------------------------------------------------- #
# 协议常量
# --------------------------------------------------------------------------- #
_PLATFORM = 4330403
_APP_VERSION = "V8.22.1035.3031"
_INFO_URL = "https://bkliveinfo.ysp.cctv.cn/"

_TEA_KEY = bytes.fromhex("59b2f7cf725ef43c34fdd7c123411ed3")
_GUARD_KEY = bytes.fromhex("110DBEC10C23E7D2E56A1CAD6914EF1B")
_XOR_KEY = bytes([132, 46, 237, 8, 240, 102, 230, 234, 72, 180, 202, 169, 145, 237, 111, 243])
_GUARD_XOR = bytes([179, 201, 83, 160, 105, 19, 173, 77])

# 编码能力声明，与服务端约定一致，改动会导致请求被判定为异常
_VCODEC_CAP = base64.b64encode(b"H(30:1080,60:1080|30:1080,60:1080)").decode()

UA = "qqlive"
REFERER = "https://live.cctv.cn/"

# 取清单和分片时带上的头。服务端对缺 Referer 的请求更容易回 403，
# 与常规播放器请求保持一致。
HLS_HEADERS = {
    "Accept": "application/vnd.apple.mpegurl,application/json,*/*",
    "Referer": REFERER,
}

# 一次分片采样读多少字节（用于测速和读 SPS 里的真实分辨率）
SAMPLE_BYTES = 262144

# 清单请求的总时限。**不要往小里调**：曾经压到 3 秒，结果慢节点被判死、
# 换入口把票也换得更勤，反而更容易撞上按 IP 限流——表现为「播一分多钟
# 就转圈、然后定住」。这里的值只兜住「上游彻底挂住」的极端情况，正常
# 响应几十毫秒，够不上限。
MANIFEST_TIMEOUT = 10.0

# 码率档位 → 高度，用于给探测阶段提供分辨率提示
DEFN_HEIGHT = {"fhd": 1080, "shd": 720, "hd": 540}

# (slug, 显示名, cnlid, livepid, 档位)
CHANNELS: tuple[tuple[str, str, str, str, str], ...] = (
    ("cctv1", "CCTV-1 综合", "2024078201", "600001859", "fhd"),
    ("cctv2", "CCTV-2 财经", "2024075401", "600001800", "fhd"),
    ("cctv3", "CCTV-3 综艺", "2024068501", "600001801", "fhd"),
    ("cctv4", "CCTV-4 中文国际", "2029797101", "600001814", "fhd"),
    ("cctv5", "CCTV-5 体育", "2024078401", "600001818", "fhd"),
    ("cctv5p", "CCTV-5+ 体育赛事", "2024078001", "600001817", "fhd"),
    ("cctv6", "CCTV-6 电影", "2013693901", "600108442", "fhd"),
    ("cctv7", "CCTV-7 国防军事", "2024072001", "600004092", "fhd"),
    ("cctv8", "CCTV-8 电视剧", "2029793001", "600001803", "fhd"),
    ("cctv9", "CCTV-9 纪录", "2024078601", "600004078", "fhd"),
    ("cctv10", "CCTV-10 科教", "2024078701", "600001805", "fhd"),
    ("cctv11", "CCTV-11 戏曲", "2027248701", "600001806", "fhd"),
    ("cctv12", "CCTV-12 社会与法", "2027248801", "600001807", "fhd"),
    ("cctv13", "CCTV-13 新闻", "2029797201", "600001811", "fhd"),
    ("cctv14", "CCTV-14 少儿", "2027248901", "600001809", "fhd"),
    ("cctv15", "CCTV-15 音乐", "2027249001", "600001815", "fhd"),
    ("cctv16", "CCTV-16 奥林匹克", "2027249101", "600098637", "fhd"),
    ("cctv17", "CCTV-17 农业农村", "2027249401", "600001810", "fhd"),
    # 4K / 8K 频道（CCTV-4K、CCTV-8K、CCTV-16 4K）匿名接口只给 1080P，
    # 实测解出来的 SPS 全是 1920×1080，真 4K 要登录 + 会员。既然拿不到 4K，
    # 这三个台就没有存在意义，直接不取——省三次请求，也少三个播放时会失败的台。
    ("cgtn", "CGTN", "2024181701", "600014550", "fhd"),
    ("cgtnfr", "CGTN 法语", "2024181801", "600084704", "fhd"),
    ("cgtnru", "CGTN 俄语", "2024181901", "600084758", "fhd"),
    ("cgtnar", "CGTN 阿拉伯语", "2024182001", "600084782", "fhd"),
    ("cgtnes", "CGTN 西班牙语", "2024182101", "600084744", "fhd"),
    ("cgtndoc", "CGTN 纪录", "2024182301", "600084781", "fhd"),
    # 三个剧场频道只认 720P 档，报 fhd 会被回 iretcode=25「无登录信息」
    ("cctvfyjc", "CCTV 风云剧场", "2025637103", "600099658", "shd"),
    ("cctvdyjc", "CCTV 第一剧场", "2026874203", "600099655", "shd"),
    ("cctvhjjc", "CCTV 怀旧剧场", "2026874303", "600099620", "shd"),
    ("bjws", "北京卫视", "2024052703", "600002309", "fhd"),
    ("jsws", "江苏卫视", "2024171103", "600002521", "fhd"),
    ("dfws", "东方卫视", "2024054503", "600002483", "fhd"),
    ("zjws", "浙江卫视", "2024054703", "600002520", "fhd"),
    ("hnws", "湖南卫视", "2024054803", "600002475", "fhd"),
    ("hbws", "湖北卫视", "2024171203", "600002508", "fhd"),
    ("gdws", "广东卫视", "2024060903", "600002485", "fhd"),
    ("gxws", "广西卫视", "2024060703", "600002509", "fhd"),
    ("hljws", "黑龙江卫视", "2029797003", "600002498", "fhd"),
    ("hainanws", "海南卫视", "2024055603", "600002506", "fhd"),
    ("cqws", "重庆卫视", "2024061103", "600002531", "fhd"),
    ("szws", "深圳卫视", "2024061303", "600002481", "fhd"),
    ("scws", "四川卫视", "2024061403", "600002516", "fhd"),
    ("henanws", "河南卫视", "2029797303", "600002525", "fhd"),
    ("dnws", "东南卫视", "2024061503", "600002484", "fhd"),
    ("gzws", "贵州卫视", "2024061603", "600002490", "fhd"),
    ("jxws", "江西卫视", "2024061703", "600002503", "fhd"),
    ("lnws", "辽宁卫视", "2024171303", "600002505", "fhd"),
    ("ahws", "安徽卫视", "2024171403", "600002532", "fhd"),
    ("hebws", "河北卫视", "2024171503", "600002493", "fhd"),
    ("sdws", "山东卫视", "2029787903", "600002513", "fhd"),
    ("tjws", "天津卫视", "2019927003", "600152137", "fhd"),
    ("jlws", "吉林卫视", "2025561503", "600190405", "fhd"),
    ("saxws", "陕西卫视", "2029795103", "600190400", "fhd"),
    ("nxws", "宁夏卫视", "2025608503", "600190737", "fhd"),
    ("nmgws", "内蒙古卫视", "2025561203", "600190401", "fhd"),
    ("ynws", "云南卫视", "2025561303", "600190402", "fhd"),
    ("shanxiws", "山西卫视", "2025560803", "600190407", "fhd"),
    ("gsws", "甘肃卫视", "2025561703", "600190408", "fhd"),
    ("qhws", "青海卫视", "2025559103", "600190406", "fhd"),
    ("xizangws", "西藏卫视", "2025558003", "600190403", "fhd"),
    ("xjws", "新疆卫视", "2019927403", "600152138", "fhd"),
    ("cetv1", "CETV-1", "2022823801", "600171827", "fhd"),
    ("cctvgx", "国学频道", "2029360403", "600213139", "fhd"),
)

CHANNEL_BY_SLUG = {row[0]: row for row in CHANNELS}

# iretcode 的含义，用于给出能看懂的日志
_ERR_HINT = {
    8: "频道瞬时无信号（节目切换空档），会立刻重试",
    12: "应版权方要求暂停提供（平台授权问题，无法绕过）",
    14: "请求格式被拒绝（协议可能已变更）",
    25: "需要登录（该频道匿名接口不开放）",
    400: "参数错误（频道号可能失效）",
}


_pace_lock = threading.Lock()
_pace_last = 0.0

# 出口级熔断。上游按 IP 限流，一旦被限就是「所有频道一起 403」——这时候还会
# 把剩下几十个台挨个敲一遍，恰好把限流拖得更长，下次恢复得更慢。实测被限后
# 硬跑一轮要 4 分钟、结果 0 条；熔断后几秒就停手。
_deny_lock = threading.Lock()
_deny_streak = 0
_deny_until = 0.0
# 连续被拒时的冷却阶梯（秒）：30 → 1 分钟 → 2 分钟 → 5 分钟 → 10 分钟。
# 固定 30 秒时，冷却一到又去敲、再被拒再等 30 秒，等于自己把出口的惩罚期
# 一轮轮续住；每成功一次（note_ok）清零，恢复到 30 秒档。
_DENY_SCHEDULE = (30.0, 60.0, 120.0, 300.0, 600.0)
_DENY_SECONDS = _DENY_SCHEDULE[0]
_DENY_STREAK = 8
_deny_trips = 0
# 两类拒绝要分开看：接口级（play_info）403/429 才是真限流；清单地址的 403
# 多数只是「这张票用旧了」——央视频一个清单地址连取 2~5 次就 403，换张票立刻
# 恢复，是设计内行为。以前两者同权，正常换票就把出口冷却顶出来了：一冷却就
# 停止换票、只发旧清单，于是画面播一会儿卡一下、换个台直接黑屏。
#
# 判断依据（实测）：出口 IPv4 对清单一律 403 的那段时间，同一个出口的
# play_info 接口仍然 200 —— 说明清单 403 不是「整条出口被封」，不该触发冷却。
# 所以清单 403 只用于本地的退避，不触发出口熔断。
_DENY_WEIGHT = {"api": 3, "manifest": 0}
_DENY_POINTS = _DENY_STREAK * 3

# ---- 按地址族的出口冷却（2026-12-16 实测）--------------------------------
# 上游按「单个出口地址」记账：实测 IPv4 与 IPv6 各算各的，一条被限另一条
# 可能完全正常。2026-12-17 E4 双族轮换实测（90 秒续票节奏）：
#   - 单族用到底：23~39 次（33~59 分钟）后 403；
#   - 封禁后恢复：20~40 分钟（首个重罚样本约 60 分钟）；每 10 分钟单探不续期；
#   - 一条封了切另一条，6 次切换全部接住（但余量最薄的一次仅 2 秒）。
# 所以冷却阶梯按实测缩短到 10/15/20 分钟（累计 10/25/45 分钟，之后每 20 分钟
# 一次），探到恢复就立刻可用：最坏情况比恢复晚 ≤ 10 分钟被发现。
#
# 惩罚期内反复去敲很可能把罚期续长（每 2 分钟探一次那次拖到 3 小时+，每 10
# 分钟探一次仍按时恢复），所以这里按族记冷却：
#   - 被封的族在冷却期内不再发请求（resolve 直接跳过它）；
#   - 到期后放行一次当探测，成功就清零（note_family_ok），再 403 则升档；
#   - auto 模式下一条族冷却了就换另一条族用新票重来（见 resolve）。
# 清单 URL 与取票时的地址族绑定：拿着同族被封时取的票去另一族取清单仍然
# 403，所以换族必须整轮重来（重新 play_info + 清单），不能只换连接。
_FAMILY_SCHEDULE = (600.0, 900.0, 1200.0)    # 10 / 15 / 20 分钟（累计 10/25/45）
_AUTO_ORDER = ("ipv4", "ipv6")               # auto 的默认顺序：v4 更通用
_family_until: dict[str, float] = {}
_family_trips: dict[str, int] = {}
_pref_family = ""                            # 最近一次成功的族，auto 优先用它


def _family_name(resp_or_family) -> str:
    """从 Response.family（socket.AF_*）或族名换成 ``ipv4``/``ipv6``，认不出给空串。"""
    fam = getattr(resp_or_family, "family", resp_or_family)
    if fam == socket.AF_INET:
        return "ipv4"
    if fam == socket.AF_INET6:
        return "ipv6"
    return ""


def family_blocked(family: str) -> bool:
    """这一族是否还在 403 惩罚冷却期内。到期自动放行（下一次请求就是探测）。"""
    if family not in _AUTO_ORDER:
        return False
    until = _family_until.get(family, 0.0)
    if not until:
        return False
    if time.time() < until:
        return True
    _family_until.pop(family, None)
    return False


def family_wait(family: str) -> int:
    """这一族还剩多少秒冷却；没冷却返回 0。"""
    until = _family_until.get(family, 0.0)
    return max(0, int(until - time.time() + 0.999)) if until else 0


def family_waits() -> dict[str, int]:
    """两族各自还剩多少秒冷却。面板黄条据此说清是 IPv4、IPv6 还是双限流。"""
    return {f: family_wait(f) for f in _AUTO_ORDER}


def note_family_blocked(family: str) -> None:
    """这一族被 403 拒了：按阶梯（15→30→60 分钟）进冷却。"""
    if family not in _AUTO_ORDER:
        return
    with _deny_lock:
        trips = _family_trips.get(family, 0) + 1
        _family_trips[family] = trips
        delay = _FAMILY_SCHEDULE[min(trips - 1, len(_FAMILY_SCHEDULE) - 1)]
        _family_until[family] = time.time() + delay


def note_family_ok(family: str) -> None:
    """这一族通了：清掉冷却与连续被封次数，并记成 auto 的首选族。"""
    global _pref_family
    if family not in _AUTO_ORDER:
        return
    with _deny_lock:
        _family_until.pop(family, None)
        _family_trips.pop(family, None)
        _pref_family = family


def families_exhausted() -> bool:
    """两条地址族是否都在惩罚冷却中（auto 已经无族可用）。"""
    return all(family_blocked(f) for f in _AUTO_ORDER)


def denied() -> bool:
    """出口是否正处于限流冷却中。"""
    return time.time() < _deny_until or families_exhausted()


def note_denied(kind: str = "api") -> None:
    """记一次「被上游拒绝」。按权重累计，够了就认为整条出口被限，停一会儿。

    ``kind="manifest"`` 权重为 0：清单 403 是换票信号，不是出口被封。
    每次熔断按 ``_DENY_SCHEDULE`` 逐级拉长，成功一次由 ``note_ok`` 清零。
    """
    global _deny_streak, _deny_until, _deny_trips
    weight = _DENY_WEIGHT.get(kind, 1)
    if weight <= 0:
        return
    with _deny_lock:
        _deny_streak += weight
        if _deny_streak >= _DENY_POINTS:
            delay = _DENY_SCHEDULE[min(_deny_trips, len(_DENY_SCHEDULE) - 1)]
            _deny_until = time.time() + delay
            _deny_trips += 1
            _deny_streak = 0


def note_ok() -> None:
    global _deny_streak, _deny_trips
    with _deny_lock:
        _deny_streak = 0
        _deny_trips = 0


def reset_deny() -> None:
    """测试用：清掉熔断、按族冷却与首选族状态。"""
    global _deny_streak, _deny_until, _deny_trips, _pref_family
    with _deny_lock:
        _deny_streak = 0
        _deny_until = 0.0
        _deny_trips = 0
        _family_until.clear()
        _family_trips.clear()
        _pref_family = ""


def pace(min_gap: float = 0.3) -> None:
    """全局节拍器：所有请求串行发出。

    实测同一条链路上并发请求会被判为异常流量，返回的 403 和死链长得一样。
    间隔 0.3 秒时连续 10 次全部通过，再密就开始零星报错。
    """
    global _pace_last
    with _pace_lock:
        now = time.monotonic()
        wait = _pace_last + min_gap - now
        if wait > 0:
            time.sleep(wait)
            now = time.monotonic()
        _pace_last = now


def _usable(resp) -> bool:
    """状态码 2xx 且有内容才算拿到东西。"""
    return 200 <= resp.status < 300 and bool(resp.body)


class YspError(RuntimeError):
    """获取播放信息失败。"""


class YspUnavailable(YspError):
    """频道被平台限制，重试也没用。"""


class YspTransient(YspError):
    """上游说这个频道**此刻**没有信号，但过一两秒可能就有了（iretcode=8）。

    和 ``YspUnavailable`` 的区别在于「该不该再问」：那个是授权没了，问一百次
    也是同一句话；这个是节目切换的空档——用户现场的表现就是「点进去报
    iretcode=8，退出来重进又好了」，说明它自己会恢复。

    所以这类失败要**原地、立刻、同一条路**再问一次，而不是睡 1.2 秒或者换
    地址族：空档只有一两秒，等完反而错过了。
    """


class YspRateLimited(YspError):
    """出口被限流（取票或清单 403/429）。

    ``family`` 是这次请求实际走的地址族（``ipv4``/``ipv6``/空串）：resolve
    据此把被拒的那一族记进冷却，换另一族用新票重来；手动固定单族时直接停手，
    冷却期内不再发请求。
    """

    def __init__(self, message: str, family: str = "") -> None:
        super().__init__(message)
        self.family = family


# --------------------------------------------------------------------------- #
# 请求参数组装
# --------------------------------------------------------------------------- #
def _u32(v: int) -> int:
    return v & 0xFFFFFFFF


def _encrypt_block(block: bytes, key: bytes) -> bytes:
    """16 轮分组编码，大端序。"""
    y, z = struct.unpack(">2I", block)
    k = struct.unpack(">4I", key)
    total = 0
    for _ in range(16):
        total = _u32(total + 2654435769)
        y = _u32(y + _u32(_u32(_u32(z << 4) + k[0]) ^ _u32(z + total) ^ _u32((z >> 5) + k[1])))
        z = _u32(z + _u32(_u32(_u32(y << 4) + k[2]) ^ _u32(y + total) ^ _u32((y >> 5) + k[3])))
    return struct.pack(">2I", y, z)


def _checksum(buf: bytes) -> int:
    """滚动校验：v = 131*v + b，取 31 位。"""
    v = 0
    for b in buf:
        v = 131 * v + b & 0x7FFFFFFF
    return v


def _encrypt_packet(data: bytes, key: bytes) -> bytes:
    """分组编码，链接式变换 + 一字节填充长度，前置随机字节。"""
    pad = (8 - (len(data) + 10) % 8) % 8
    plain = bytes([os.urandom(1)[0] & 0xF8 | pad]) + os.urandom(pad) + os.urandom(2) + data + bytes(7)
    out, prev_plain, prev_cipher = b"", bytes(8), bytes(8)
    for off in range(0, len(plain), 8):
        mixed = bytes((a ^ b for a, b in zip(plain[off:off + 8], prev_cipher)))
        cipher = bytes((a ^ b for a, b in zip(_encrypt_block(mixed, key), prev_plain)))
        out += cipher
        prev_plain, prev_cipher = mixed, cipher
    return out


def _lp(text: str) -> bytes:
    """16 位长度前缀 + 内容。"""
    raw = text.encode() if isinstance(text, str) else text
    return struct.pack(">H", len(raw)) + raw


def _xor(data: bytes, key: bytes) -> bytes:
    n = len(key)
    return bytes((a ^ key[i % n] for i, a in enumerate(data)))


def _make_guard(ts: int, guid: str) -> str:
    """校验串：再套一层分组编码 + 独立掩码。"""

    def tail(value: object) -> str:
        text = str(value)
        return text[-5:] if len(text) >= 5 else ""

    body = struct.pack(">I", ts) + _lp(tail(guid)) + _lp(tail("null")) + _lp(tail("null")) + _lp("-1")
    plain = _lp(body)
    enc = _encrypt_packet(plain, _GUARD_KEY) + struct.pack(">I", _checksum(plain))
    return _xor(enc, _GUARD_XOR).hex().upper()


def make_ckey(channel_id: str) -> dict:
    """构造请求键值。字段顺序不能动，长度前缀是协议的一部分。"""
    ts = int(time.time())
    guid = os.urandom(16).hex()
    guard = _make_guard(ts, guid)
    uid = os.urandom(4).hex().upper()

    body = (
        bytes.fromhex("0000004200000004000004d2")
        + struct.pack(">I", _PLATFORM)
        + struct.pack(">I", 0)
        + struct.pack(">I", ts)
        + _lp("dcgh")
        + _lp("_zj1A5Gh6QYcxWjIUGos2w==")
        + _lp(_APP_VERSION)
        + _lp(str(channel_id))
        + _lp(guid)
        + struct.pack(">I", 1)
        + struct.pack(">I", 1)
        + _lp(uid)
        + _lp("nil")
        + _lp("57eab0c4-2c58-44c6-8ae9-dd2757525dc5")
        + _lp("nil")
        + _lp("v0.1.000")
        + _lp("com.cctv.yangshipin.app.iphone")
        + _lp(str(_PLATFORM))
        + _lp("ex_json_bus")
        + _lp("ex_json_vs")
        + _lp(guard)
    )

    packet = bytearray(struct.pack(">H", len(body)) + body)
    # 第 18..22 字节是包内校验位，必须在整包算好后再回填
    packet[18:22] = struct.pack(">I", _checksum(bytes(packet)))
    raw = bytes(packet)

    enc = _encrypt_packet(raw, _TEA_KEY) + struct.pack(">I", _checksum(raw))
    b64 = base64.b64encode(_xor(enc, _XOR_KEY)).decode().replace("+", "_").replace("/", "-").rstrip("=")
    return {
        "cKey": "--01" + b64,
        "guid": guid,
        "ts": ts,
        "flowId": "%s_%d" % (uuid.uuid4().hex.upper(), _PLATFORM),
    }


# --------------------------------------------------------------------------- #
# 播放信息获取
# --------------------------------------------------------------------------- #
def play_info(
    cnlid: str,
    livepid: str,
    defn: str = "fhd",
    client: HttpClient | None = None,
    ip_mode: str = "auto",
) -> dict:
    """换取频道播放信息，原样返回接口的 JSON。

    ``ip_mode`` 是地址族三态 auto/ipv4/ipv6，只作用于本次自建的客户端。
    """
    if denied():
        wait = max(1, int(_deny_until - time.time() + 0.999))
        raise YspError(f"上游限流中，暂停请求（约 {wait} 秒）")
    token = make_ckey(cnlid)
    query = urlencode({
        "atime": "120", "livepid": livepid, "cnlid": cnlid,
        "appVer": _APP_VERSION, "app_version": "300090", "caplv": "1",
        "cmd": "2", "defn": defn, "device": "iPhone", "encryptVer": "4.2",
        "getpreviewinfo": "0", "hevclv": "0", "lang": "zh-Hans_CN", "livequeue": "0",
        "logintype": "1", "nettype": "1", "newnettype": "1",
        "newplatform": str(_PLATFORM), "platform": str(_PLATFORM),
        "sdtfrom": "v3021", "spacode": "23", "spaudio": "1", "spdemuxer": "6",
        "spdrm": "2", "spdynamicrange": "1", "spflv": "1", "spflvaudio": "1",
        "sphdrfps": "60", "sphttps": "1", "spvcode": _VCODEC_CAP, "spvideo": "4",
        "stream": "1", "system": "1", "sysver": "ios18.2.1", "uhd_flag": "0",
        "cKey": token["cKey"], "guid": token["guid"], "fntick": str(token["ts"]),
        "flowid": token["flowId"], "playbacktime": "0",
    })

    client = client or HttpClient(
        user_agent=UA, timeout=10, retries=2, ip_mode=ip_mode
    )
    pace()
    resp = client.get(_INFO_URL + "?" + query, headers={"Accept": "application/json"})
    if resp.status in (403, 429):
        note_denied()
        raise YspRateLimited(f"接口限流（{resp.status or resp.error}）",
                             family=_family_name(resp))
    if _usable(resp):
        note_ok()
    if not _usable(resp):
        raise YspError(f"接口无响应（{resp.error or resp.status}）")

    try:
        data = json.loads(resp.text)
    except ValueError as exc:
        raise YspError("接口返回不是 JSON") from exc

    code = int(data.get("iretcode", -1))
    if code != 0:
        hint = _ERR_HINT.get(code, str(data.get("errinfo") or ""))
        if code == 12:
            raise YspUnavailable(f"iretcode={code} {hint}")
        if code == 8:
            # 单独的异常类型，让 resolve 知道「这个值得立刻再问一次」，而不是
            # 当成「这条路不行」去换地址族、睡 1.2 秒（见 YspTransient）。
            raise YspTransient(f"iretcode={code} {hint}")
        raise YspError(f"iretcode={code} {hint}")
    return data


def play_urls(info: dict) -> list[str]:
    """从播放信息里挑出所有候选地址，主线路在前。"""
    urls: list[str] = []
    primary = info.get("playurl") or ""
    if primary:
        urls.append(primary)
    for item in info.get("backurl_list") or []:
        url = item if isinstance(item, str) else (item.get("url") or "")
        if url:
            urls.append(url)
    # 去重且保序
    seen: set[str] = set()
    return [u for u in urls if not (u in seen or seen.add(u))]


def seg_url(playlist_url: str, seg_line: str) -> str:
    """把分片行拼到 token 目录下。

    playurl 形如 ``…/<token>/<cnlid>.m3u8``，分片必须落在 ``…/<token>/`` 里。
    直接 urljoin 会丢掉 token，得到根路径 → 403。
    """
    base = urlsplit(playlist_url)
    seg = urlsplit(seg_line)
    path = base.path.rstrip("/")
    if path.endswith(".m3u8"):
        path = path.rsplit("/", 1)[0]
    return urlunsplit((base.scheme, base.netloc, path + "/" + seg.path.lstrip("/"),
                       seg.query or base.query, ""))


def _segment_seconds(text: str) -> float:
    """从媒体清单里读分片时长：优先最后一个 EXTINF，否则用 TARGETDURATION。"""
    last_extinf = 0.0
    target = 0.0
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            try:
                last_extinf = float(line.split(":", 1)[1].split(",")[0])
            except ValueError:
                pass
        elif line.startswith("#EXT-X-TARGETDURATION:"):
            try:
                target = float(line.split(":", 1)[1])
            except ValueError:
                pass
    return last_extinf or target


def parse_segments(text: str) -> list[str]:
    return [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]

def _families_for(base_mode: str) -> list[str]:
    """这次 resolve 可按顺序尝试的地址族。

    - 面板固定 ipv4 / ipv6：**严格只走这一族**（在冷却中就直接报冷却，不偷换）；
    - auto：上次成功的族优先，其余按 v4→v6；跳过还在冷却的族。
    """
    if base_mode in _AUTO_ORDER:
        return [] if family_blocked(base_mode) else [base_mode]
    order = list(_AUTO_ORDER)
    if _pref_family in order:
        order.remove(_pref_family)
        order.insert(0, _pref_family)
    return [f for f in order if not family_blocked(f)]


def preferred_family() -> str:
    """auto 模式下 relay 取清单该走的族：与 resolve 刚选的那条保持一致。

    清单 URL 与取票时的出口族绑定（实测），所以 relay 用 HttpClient（auto 交给
    系统挑族）去取央视频清单时，必须用同一条族；否则取票走 v4、系统默认走 v6，
    清单就 403。最近成功的族优先，全部冷却时退回默认第一族（反正请求会被拒）。
    """
    fams = _families_for("auto")
    if fams:
        return fams[0]
    return _pref_family if _pref_family in _AUTO_ORDER else _AUTO_ORDER[0]


def _family_label(family: str) -> str:
    return {"ipv4": "IPv4", "ipv6": "IPv6"}.get(family, family)


def _cooling_message(base_mode: str) -> str:
    """可用族都在冷却时给一句能看懂的提示（说清哪一族、大约还要等几分钟）。"""
    if base_mode in _AUTO_ORDER:
        mins = max(1, (family_wait(base_mode) + 59) // 60)
        return f"列表 403：{_family_label(base_mode)} 出口限流冷却中，约 {mins} 分钟后自动重试"
    waits = {f: family_wait(f) for f in _AUTO_ORDER if family_wait(f) > 0}
    if len(waits) >= len(_AUTO_ORDER):
        v4 = max(1, (waits["ipv4"] + 59) // 60)
        v6 = max(1, (waits["ipv6"] + 59) // 60)
        return f"列表 403：IPv4 与 IPv6 双出口均处于限流冷却中，分别约 {v4} 分钟、{v6} 分钟后自动重试"
    if waits:
        fam, sec = next(iter(waits.items()))
        mins = max(1, (sec + 59) // 60)
        return f"列表 403：{_family_label(fam)} 出口限流冷却中，约 {mins} 分钟后自动重试"
    return "列表 403：出口地址均在限流冷却中，稍后自动重试"


def _is_network_error(msg: str) -> bool:
    """连不上/超时这类「换条路可能就好」的失败（区别于上游明确给的业务错误）。"""
    return any(k in msg for k in ("接口无响应", "超时", "timed out", "Errno", "解析失败"))


def resolve(
    cnlid: str,
    livepid: str,
    defn: str = "fhd",
    client: HttpClient | None = None,
    verify_segment: bool = False,
    attempts: int = 3,
    pause: float = 1.2,
    meta: dict | None = None,
    ip_mode: str = "auto",
) -> tuple[str, dict, str]:
    """换一个当前确实能取到列表的地址，返回 (地址, 播放信息, 首个分片地址)。

    地址族策略（2026-12-16 实测重写）：
    - **取票与取清单必须用同一条出口族。** 清单 URL 与取票时的族绑定：拿着这
      条族被封时取的票去另一条族取清单仍然 403；所以「换族」= 换客户端 +
      重新 play_info + 重新取清单，整轮重来。
    - 清单或取票 403/429 说明这条族被限：记进按族冷却（15→30→60 分钟），
      冷却期内不再向它发请求（惩罚期内反复敲门会把罚期续长）。
    - auto：一条族被拒就换另一条没冷却的族（新票）；两条都冷却就停手。
    - 手动固定 ipv4 / ipv6：严格只走这一族，不偷偷换族；冷却中直接报冷却。
    - 非 403 的临时失败（iretcode=8、节点抖动、空清单）同族重试；连不上/超时
      在 auto 下换另一族试试。
    - ``verify_segment`` 打开时连分片也取一小段（更严格，但请求量翻倍，
      批量跑时容易触发限流，默认只验证播放列表）。
    - 传 ``meta`` 字典可以把顺手读到的清单信息带出来（分片时长等）。
    """
    base_mode = ip_mode if ip_mode in ("auto", "ipv4", "ipv6") else "auto"
    shared = client or HttpClient(
        user_agent=UA, timeout=10, retries=2,
        ip_mode="auto" if base_mode == "auto" else base_mode,
    )
    managed = isinstance(shared, HttpClient)

    def _fetch_info(use_client, mode_arg: str) -> dict:
        """要一次播放信息；遇到 iretcode=8 原地多问一次（空档只有一两秒，换族白等）。"""
        try:
            return play_info(cnlid, livepid, defn, use_client, ip_mode=mode_arg)
        except YspTransient:
            return play_info(cnlid, livepid, defn, use_client, ip_mode=mode_arg)

    rounds = max(1, attempts)
    last = "获取播放信息失败"
    mode = base_mode
    want_switch = False
    for round_no in range(rounds):
        if managed:
            fams = _families_for(base_mode)
            if not fams:
                last = _cooling_message(base_mode)
                break
            if round_no == 0:
                mode = fams[0]
            elif want_switch or mode not in fams:
                others = [f for f in fams if f != mode]
                mode = others[0] if others else fams[0]
        want_switch = False
        # 换族就必须换客户端：地址族在 HttpClient 创建时定死，复用同一个等于白换。
        # 自定义客户端（测试替身、别人传进来的特殊实现）不换：我们不知道它内部
        # 怎么选路，硬塞一个裸 HttpClient 反而会绕过它自己的行为。
        if managed:
            use_client = shared if mode == base_mode else shared.with_mode(mode)
            mode_arg = mode
        else:
            use_client = shared
            mode_arg = base_mode
        try:
            info = _fetch_info(use_client, mode_arg)
        except YspUnavailable:
            raise
        except YspRateLimited as exc:
            # 取票接口 403/429：判断是哪条族被限（真实响应带 family），记冷却。
            last = str(exc)
            fam = getattr(exc, "family", "") or (mode if managed and mode in _AUTO_ORDER else "")
            if managed and fam:
                note_family_blocked(fam)
                want_switch = base_mode == "auto"
                if base_mode == "auto" and _families_for(base_mode) and round_no + 1 < rounds:
                    time.sleep(min(pause, 0.4))
                    continue
                if base_mode in _AUTO_ORDER:
                    last = _cooling_message(base_mode)
                    break
            break
        except YspError as exc:
            last = str(exc)
            if "限流" in last:
                break
            if managed and base_mode == "auto" and _is_network_error(last):
                want_switch = True
            time.sleep(min(pause, 0.4) if want_switch else pause)
            continue

        urls = play_urls(info)
        if not urls:
            last = "接口没有给出地址"
            time.sleep(pause)
            continue

        blocked_family = ""
        net_fail = False
        for url in urls:
            pace()
            resp = use_client.get(
                url, limit=131072, headers=HLS_HEADERS,
                deadline=time.monotonic() + MANIFEST_TIMEOUT,
            )
            fam = ""
            if managed:
                fam = _family_name(resp) or (mode if mode in _AUTO_ORDER else "")
            if resp.status in (403, 429):
                last = f"列表 {resp.status}"
                if fam and not blocked_family:
                    blocked_family = fam
                continue
            if resp.status == 200:
                note_ok()
            if not _usable(resp) or not resp.body.lstrip().startswith(b"#EXTM3U"):
                last = f"列表 {resp.status or resp.error or '非播放列表'}"
                if resp.status == 0 or resp.error:
                    net_fail = True
                continue
            segs = parse_segments(resp.text)
            if not segs:
                last = "列表为空"
                continue
            # 这一族真的通了：清冷却/连拒计数，记成 auto 的首选族
            if fam:
                note_family_ok(fam)
            first = seg_url(url, segs[0])
            if meta is not None:
                meta["segment_seconds"] = _segment_seconds(resp.text)
                meta["segments"] = len(segs)
            if not verify_segment:
                return url, info, first
            # 顺手读一片：确认真能出流，并拿到测速和 SPS 里的真实分辨率。
            # 读不到**不算失败**——清单已经证明这条地址是活的，分片被拒多半只是
            # 出口限流（403），拿它否掉一条能播的流是过去「好多台没拉到」的主因。
            pace()
            probe = use_client.get(
                first, limit=SAMPLE_BYTES, headers=HLS_HEADERS,
                deadline=time.monotonic() + MANIFEST_TIMEOUT * 2,
            )
            if meta is not None:
                meta["segment_status"] = probe.status
                if _usable(probe):
                    meta["segment_body"] = probe.body
                    meta["speed_mbps"] = probe.speed_mbps
                    meta["ttfb_ms"] = probe.ttfb_ms
            return url, info, first

        if blocked_family:
            # 新鲜票取清单仍然 403：这条族被限，记冷却；auto 换另一条族整轮重来。
            note_family_blocked(blocked_family)
            want_switch = base_mode == "auto"
        elif net_fail and managed and base_mode == "auto":
            # 连不上/超时：不记冷却（可能只是这一下抖动），但先试另一条族
            want_switch = True

        if round_no + 1 < rounds:
            # 不再「越等越久」：换族/换节点立刻重来，区间只留节拍器收尾的时间。
            time.sleep(min(pause, 0.4))

    if managed and base_mode in _AUTO_ORDER and family_blocked(base_mode):
        last = _cooling_message(base_mode)
    raise YspError(last)
