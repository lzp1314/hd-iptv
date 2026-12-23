"""配置加载：config.toml + 环境变量覆盖。"""

from __future__ import annotations

import json
import os
import re
import shutil
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

# 包内自带的配置模板。容器里把 config/ 挂载成空目录时（最常见的一种翻车方式），
# 靠它把默认配置补齐，否则频道模板为空会直接产出 0 个频道。
DEFAULTS_DIR = Path(__file__).resolve().parent / "defaults"
DEFAULT_FILES = ("config.toml", "channels.txt", "sources.toml")
DEFAULT_CONFIG_DIRNAME = "config"

# 面板上可改的项存这里，而不是回写 config.toml：
# TOML 没有标准写入库，手写补丁容易把注释和格式搞乱。
PANEL_FILE = "panel.json"

# 允许面板修改的数值项及其取值范围，越界一律夹回区间内
PANEL_BOUNDS = {
    "interval_hours": (0.0, 168.0),
    "playlist_ttl": (1.0, 60.0),
    "cache_mb": (0.0, 4096.0),
}

_FALSE_WORDS = {"0", "false", "off", "no", "关", "关闭", ""}

# 面板上的「内置模块」到它包含的底层源名。
# 一层映射给三处共用：面板开关、采集跳过、订阅分组，都认展示名，关一个开关
# 就把它下面所有源一起关掉/摘掉，不会出现「列表合并了开关还是两个」的错位。
#
# 运营商 / 官方类来源与第三方公开源分开管理：
#   - 湖北移动源：项目内置的湖北移动清单（hubei-mobile.m3u），仅湖北移动可用；
#     底层采集源名仍叫「运营商官方源」（sources.toml / 环境变量 / 旧配置都沿用它），
#     展示名从 v0.11.37 起改成「湖北移动源」，旧名由 LEGACY_MODULE_NAMES 归一；
#   - 本省官方源：按面板保存的省份 + 运营商去公开库拉的本省运营商单播清单；
#     湖北移动下默认关闭（与内置运营商源重复），面板可手动打开；
#   - 第三方聚合源：各省广电 / 央视官方 CDN（「官方直连」）与公开聚合线路都是
#     外部公开清单，合并成一组管理（v0.11.36 起「官方直连」并入这里）。
# 「移动IPTV-本省专用」默认关闭，不再塞进内置分组，留在「更多源」里单独开关。
# 字典的键顺序就是面板卡片的默认展示顺序（自选订阅「选模块」清单也按这个顺序）；
# 少儿频道不在这个字典里，前端把它排在「第三方聚合源」前。
# 旧展示名 → 新展示名（panel.json / 订阅预设 / result.json 里的历史名字都走这里归一）
LEGACY_MODULE_NAMES: dict[str, str] = {"运营商官方源": "湖北移动源"}

BUILTIN_MODULES: dict[str, tuple[str, ...]] = {
    "湖北移动源": ("运营商官方源",),
    "央视频": ("综合频道", "央视官方"),
    "本省官方源": ("本省自动源", "本省官方源"),
    "咪咕视频": ("咪咕视频",),
    "第三方聚合源": ("官方直连", "聚合源-多线路", "聚合源-公开转播", "聚合源-精简线路", "聚合源-优选IP"),
}


def default_module_order() -> list[str]:
    """面板模块卡片的默认顺序：内置模块 + 少儿频道（排在「第三方聚合源」前）。"""
    from .kids import KIDS_MODULE

    names = list(BUILTIN_MODULES)
    if "第三方聚合源" in names:
        names.insert(names.index("第三方聚合源"), KIDS_MODULE)
    else:
        names.append(KIDS_MODULE)
    return names


def order_modules(names: list[str], saved: list[str] | None = None) -> list[str]:
    """按面板保存的顺序排列模块名。

    保存的顺序里：不存在的名字忽略、重复的去掉；没列到的（新加的模块、
    老配置里没有这一项）按传入的默认顺序补在后面，保证每个模块都在。
    """
    available = [str(n) for n in names if str(n)]
    picked: list[str] = []
    for raw in saved or []:
        name = str(raw or "").strip()
        if name in available and name not in picked:
            picked.append(name)
    picked.extend(n for n in available if n not in picked)
    return picked


def display_module(source_name: str) -> str:
    """底层源名 → 面板展示的模块名。不在内置模块里的源原样返回。"""
    name = str(source_name or "").strip()
    # 旧展示名（「运营商官方源」）先归一成新名，旧配置、旧订阅、旧结果不用迁移
    name = LEGACY_MODULE_NAMES.get(name, name)
    for module, members in BUILTIN_MODULES.items():
        if name == module or name in members:
            return module
    return name


# 自选订阅预设（/playlist.m3u?sub=<预设id>）里模块的短键：内置模块 + 少儿固定，
# 其余源（自定义源 / 更多源）用 ``x:<名称>``，避免和英文短键撞名。
# 「湖北移动源」沿用旧短键 official，已有预设 / 链接不受改名影响。
MODULE_KEYS: dict[str, str] = {
    "湖北移动源": "official",
    "本省官方源": "local",
    "央视频": "ysp",
    "咪咕视频": "migu",
    "第三方聚合源": "agg",
    "少儿频道": "kids",
}
KEY_MODULES: dict[str, str] = {v: k for k, v in MODULE_KEYS.items()}
# 旧版「官方直连」是独立模块、短键 direct；v0.11.36 起并入「第三方聚合源」。
# 旧预设里还写着 direct 的照旧认（落到聚合源整组），链接不会变空/404。
LEGACY_MODULE_KEYS: dict[str, str] = {"direct": "第三方聚合源"}


def module_token(name: str) -> str:
    """展示模块名 → 自选订阅 URL 用的 token。"""
    module = display_module(name) or str(name or "").strip()
    return MODULE_KEYS.get(module, f"x:{module}")


def token_module(token: str) -> str:
    """自选订阅 token → 展示模块名。认短键，也认 ``x:<名称>`` 与直接写的模块名。"""
    t = str(token or "").strip()
    if not t:
        return ""
    if t.startswith("x:"):
        # 旧预设可能写成 x:运营商官方源，同样按展示名归一
        return display_module(t[2:].strip())
    if t in KEY_MODULES:
        return KEY_MODULES[t]
    if t in LEGACY_MODULE_KEYS:
        return LEGACY_MODULE_KEYS[t]
    return display_module(t)


def module_members(module: str) -> tuple[str, ...]:
    """展示模块名 → 它包含的底层源名；非内置模块返回它自己。"""
    name = str(module or "").strip()
    return BUILTIN_MODULES.get(name, (name,))


# 模块级地址族三态。auto = 系统默认选路 + 403 换族重试（默认，等同旧行为）；
# ipv4 / ipv6 = 该模块只走这一族。存 panel.json 的 module_ip_mode 字典里。
IP_MODES = ("auto", "ipv4", "ipv6")

# 湖北移动源的下发地址是 [2409:...] 这类 IPv6 边缘，只允许 auto / ipv6；
# 面板上给它选 ipv4 会被归一化掉，避免把湖北本省源直接搞废。
IPV4_FORBIDDEN_MODULES = frozenset({"湖北移动源"})

# 环境变量按模块名给默认值，面板里改过的值优先（对齐 pad_mode / auto_switch 的优先级）
MODULE_IP_ENV = {
    "央视频": "HDIPTV_YSP_IP_MODE",
    "咪咕视频": "HDIPTV_MIGU_IP_MODE",
    "湖北移动源": "HDIPTV_OFFICIAL_IP_MODE",
    "第三方聚合源": "HDIPTV_AGG_IP_MODE",
    # 少儿频道是独立采集模块，也要能单独选地址族（它自己抓央视频/咪咕/聚合三路）
    "少儿频道": "HDIPTV_KIDS_IP_MODE",
}


def coerce_ip_mode(value, module: str = "") -> str:
    """把面板/环境来的地址族值收敛成三态；非法或该模块不允许的回落 auto。"""
    mode = str(value or "").strip().lower()
    if mode not in IP_MODES:
        return "auto"
    if mode == "ipv4" and display_module(module) in IPV4_FORBIDDEN_MODULES:
        return "auto"
    return mode


def merge_ip_modes(current, incoming) -> dict:
    """把面板提交的「模块 → 地址族」合并进已有配置，只改提交了的那几项。

    面板的模块弹窗一次只提交当前模块；若直接覆盖整张表，其它模块已选的
    地址族会被清掉、悄悄退回 auto。这里按模块合并，和 write_panel 的
    「别把没提交的项冲掉」是同一个原则。
    """
    merged = {
        display_module(str(k).strip()[:128]): coerce_ip_mode(v, str(k))
        for k, v in (current or {}).items()
        if str(k).strip()
    } if isinstance(current, dict) else {}
    if isinstance(incoming, dict):
        for name, mode in incoming.items():
            key = display_module(str(name).strip()[:128])
            if key:
                merged[key] = coerce_ip_mode(mode, key)
    return merged


def as_bool(value, default: bool = True) -> bool:
    """面板 checkbox / 环境变量 / TOML 三处来的开关统一收敛成布尔。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() not in _FALSE_WORDS

# 公共节目单源：epg.pw 的国内频道表，用 display-name 反查 id
DEFAULT_EPG_SOURCE = "https://epg.pw/xmltv/epg_CN.xml"

# 默认浏览器 UA。采集和「中转层替播放器取清单」都用它：采集阶段能用它取到清单，
# 说明上游认；换成别的（比如机顶盒 UA）反而会被聚合源拒。
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)

DEFAULT_CONFIG = f"""\
[app]
name = "hd-iptv"
data_dir = "output"

[update]
interval_hours = 24
run_on_start = true
# 按本机宽带省份自动接入本省运营商单播清单（面板里也能开关，面板优先）
auto_region = true

[fetch]
user_agent = "{BROWSER_UA}"
timeout = 8
retries = 2
http_proxy = ""

[probe]
enabled = true
concurrency = 24
# 每条流采样多少字节来测速。256KB 在 4 Mbps 的 1080P 上只够读半秒，测得的是
# 「这一瞬间的爆发速度」，源头几十毫秒的抖动看不出来；512KB 才接近真实吞吐。
sample_bytes = 524288
# 单条流探测的总时限（秒）。慢滴流到点即弃，避免整轮更新卡死。
timeout = 15
# 整批探测的总预算（秒）。到点用已回来的结果收工。采样翻倍后要留出余量，
# 否则加严的代价会变成「排在后面的台根本没探到」。
budget = 210
min_speed_mbps = 0.8
# 运营商官方源单条探测时限（秒）。这类源是本省边缘，正常 0.1~0.2 秒就回；
# 挂着 10 秒的话，一条连不通的地址就白等 10 秒，上百条串行能拖成半小时。
official_timeout = 5
# 同一个台最多探几条官方地址。探通一条就算这组可用，其余直接当备用线路。
official_tries_per_channel = 2
# 连续几条超时就判定「这条网不通」，跳过剩余官方源。只认超时，不认 403/404。
official_timeout_streak = 5
# 实测速率要达到「该档画质所需带宽」的几成才算可用。0.5 意味着 1080P 只要
# 2 Mbps 就放行，而 1080P 真要 4 Mbps 才连续播——放进来就是卡一下停一下。
speed_ratio = 0.7
min_height = 720
max_height = 2160
max_per_channel = 4
allow_unknown_resolution = false
probe_playlist_children = true

[relay]
playlist_ttl = 5.0
cache_mb = 96
mode = "direct"
# 自动换源：播放中某条线路被上游拒、或者清单冻住时，是否自动切到这个台的
# 下一条线路。开着更抗封（一条挂了还有替补），关掉则固定第一条不变——排查
# 「到底哪条线路有问题」、或者线路之间来回跳的时候用。
auto_switch = true

[migu]
# 咪咕视频：央视/卫视等公开频道，播放时按 pID 现换票。
# 账号留空 = 游客（最高标清）；填了按账号权益给高清及以上。
# 账号与令牌只在本机参与换票，不写进播放地址、日志或订阅列表。
enabled = true
user_id = ""
token = ""
# 画质档位：2 标清 / 3 高清 / 4 蓝光 / 7 原画 / 9 4K
# 默认高清 720P：游客走游客专用签名也真能拿到 720P（旧签名，平台才给）。
rate = 3
# H.265 默认关：面板用浏览器 hls.js，Chrome/Edge 的 MSE 解不了 H.265，
# 开了会一直转圈。要 H.265 的用户自己打开。
h265 = false
# 服务端解析真实节点默认开：只请求调度域名读一次 302，把真实节点交播放器
# 直连，清单和分片用播放器网络取——NAS 出口被节点拒绝时这是唯一能播的路。
edge_dispatch = true
# 旧的客户端就近取流（甩调度地址给播放器自己跳多层 302），默认关。
client_dispatch = false
refresh_minutes = 360

[epg]
source = "https://epg.pw/xmltv/epg_CN.xml"
ttl_hours = 6

[output]
epg_url = ""
logo_base = ""
public_url = ""
# 一个台有多条线路时，列表里只写一个固定地址，线路切换交给本机中转。
# 关掉就退回「每台一条直连地址」——那样一条线路被上游拒了就只能报错。
failover = true
"""


def read_panel(path: Path) -> dict:
    """读面板覆盖项，坏文件当作空。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def clean_names(value) -> list[str]:
    """把面板提交的频道名列表收敛成干净、去重的字符串列表。

    频道名就是 channels.txt 里的那串字，不需要额外 id；限制条数和长度只是
    防止有人往 panel.json 里塞进几兆垃圾。
    """
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    out: list[str] = []
    for item in value:
        name = str(item or "").strip()[:64]
        if name and name not in out:
            out.append(name)
        if len(out) >= 500:
            break
    return out


_SECRET_CHARS = set(
    "abcdefghijklmnopqrstuvwxyz"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "0123456789"
    "-_.~"
)


def clean_secret(value) -> str:
    """校验访问密码：留空 = 关掉密码，否则只能是 URL 安全字符。

    非法字符直接报错而不是悄悄删掉——用户会以为自己设的是原来那个密码，
    下次就进不去了。URL 里带中文、空格、斜杠在各个播放器上的编码方式不一致，
    与其猜，不如一开始就不要。
    """
    text = str(value or "").strip().strip("/")
    if not text:
        return ""
    bad = sorted({c for c in text if c not in _SECRET_CHARS})
    if bad:
        shown = " ".join("空格" if c.isspace() else c for c in bad[:5])
        raise ValueError(f"密码只能用字母、数字和 - _ . ~，这几个字符不行：{shown}")
    if len(text) > 64:
        raise ValueError("密码最多 64 个字符")
    return text


def _clean_times(value) -> list[str]:
    """时刻列表（``"HH:MM"``，面板上「时 : 分」两个输入框，可填多个）。

    宽容一点收：列表/逗号串都行，元素认 ``"03:00"``、``"3:30"``、``"3"``（默认 0 分）、
    整数 3；中文冒号也认。非法项、越界值直接丢掉，输出去重升序的 ``"HH:MM"``。
    """
    if isinstance(value, list):
        raw = value
    else:
        raw = str(value or "").replace("，", ",").split(",")
    parsed: set[tuple[int, int]] = set()
    for item in raw:
        if isinstance(item, bool) or item is None:
            continue
        text = str(item).strip().replace("：", ":")
        if not text:
            continue
        parts = text.split(":")
        try:
            hour = int(parts[0].strip())
            tail = parts[1].strip() if len(parts) > 1 else ""
            minute = int(tail) if tail else 0
        except ValueError:
            continue
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            parsed.add((hour, minute))
    return [f"{h:02d}:{m:02d}" for h, m in sorted(parsed)]


def _clean_custom_subs(value) -> list[dict]:
    """自选订阅预设：每项 ``{id, name, mods}``。

    只做形状与长度收敛（名称去换行引号、mods 去重、最多 20 组），不校验
    token 对应的模块此刻是否存在——模块以后增删时，旧预设链接不该被悄悄改掉。
    """
    if not isinstance(value, list):
        return []
    out: list[dict] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(value):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        for ch in ("\r", "\n", '"'):
            name = name.replace(ch, " ")
        name = name.strip()[:40]
        if not name:
            continue
        raw_mods = item.get("mods") if isinstance(item.get("mods"), list) else []
        mods: list[str] = []
        for tok in raw_mods:
            t = str(tok or "").strip()[:160]
            if t and t not in mods:
                mods.append(t)
            if len(mods) >= 24:
                break
        if not mods:
            continue
        pid = str(item.get("id") or "").strip()[:32] or f"p{idx + 1}"
        base, n = pid, 2
        while pid in seen_ids:
            pid = f"{base}-{n}"
            n += 1
        seen_ids.add(pid)
        out.append({"id": pid, "name": name, "mods": mods})
        if len(out) >= 20:
            break
    return out


def coerce_panel(raw: dict) -> dict:
    """把面板提交的内容收敛成合法值，非法项直接丢掉。"""
    out: dict = {}
    for key, value in (raw or {}).items():
        if key == "hidden":
            out[key] = clean_names(value)
        elif key == "main_exclude":
            # 「不进主订阅」的模块名：采集照常、自选订阅仍可选，只是主链路
            # （/playlist.m3u、/txt）不输出。缺省/空 = 全部进主订阅（老行为）。
            raw_list = value if isinstance(value, list) else str(value or "").split(",")
            out[key] = sorted({
                display_module(str(x).strip()[:128])
                for x in raw_list
                if isinstance(x, str) and x.strip()
            })
        elif key == "custom_subs":
            out[key] = _clean_custom_subs(value)
        elif key == "module_order":
            # 面板模块卡片的自定义顺序（拖拽后保存）：只存模块名、去重、限长。
            # 不校验名字此刻是否存在——模块以后增删时，order_modules 会兜底。
            raw_list = value if isinstance(value, list) else []
            order: list[str] = []
            for x in raw_list:
                if not isinstance(x, str):
                    continue
                name = display_module(x.strip()[:64])
                if name and name not in order:
                    order.append(name)
                if len(order) >= 32:
                    break
            out[key] = order
        elif key in ("ysp_times", "measure_times"):
            # 央视频独立更新时刻 / 抽测时刻（"HH:MM" 列表）。空列表是合法值：
            # ysp_times 空 = 跟随全局全量；measure_times 空 = 关闭抽测。
            out[key] = _clean_times(value)
        elif key == "disabled_modules":
            # 面板关掉的源模块。存名字而不是下标：sources.toml 增删条目后
            # 下标会错位，名字才能稳稳对上同一个模块。
            raw_list = value if isinstance(value, list) else str(value or "").split(",")
            # 归一到展示模块名：旧配置里存的「官方直连」「综合频道」等底层名，
            # 升级后要和合并后的内置模块对上，不能因为改了名字就失效。
            names = {
                display_module(str(x).strip()[:128]) for x in raw_list
                if isinstance(x, str) and x.strip()
            }
            out[key] = sorted(names)
        elif key == "module_ip_mode":
            # 每个模块的地址族三态。归一到展示模块名，值收敛成 auto/ipv4/ipv6；
            # 官方源选 ipv4 会被打回 auto（它的下发地址是 IPv6 边缘）。
            raw_map = value if isinstance(value, dict) else {}
            result: dict[str, str] = {}
            for mod, mode in raw_map.items():
                name = display_module(str(mod).strip()[:128])
                if not name:
                    continue
                result[name] = coerce_ip_mode(mode, name)
            out[key] = result
        elif key == "secret":
            # 只去掉两头的空白和斜杠，字符是否合法由 apply_settings 判定（那边能回 400）
            out[key] = str(value or "").strip().strip("/")
        elif key in ("public_url", "epg_url", "epg_source", "logo_base"):
            text = str(value or "").strip()
            # 地址类都不留尾斜杠：后面统一按 "根/logo" 拼，留一个就成双斜杠
            out[key] = text.rstrip("/") if key in ("public_url", "logo_base") else text
        elif key == "play_mode":
            text = str(value or "").strip().lower()
            if text in ("direct", "proxy"):
                out[key] = text
        elif key == "auto_region":
            out[key] = as_bool(value)
        elif key == "local_source_on":
            # 本省官方源的用户显式开关：湖北移动下默认关闭（已内置运营商源，
            # 内容重复），需要用户手动打开；其它省份没保存过就按默认开启。
            out[key] = as_bool(value)
        elif key == "auto_switch":
            out[key] = as_bool(value)
        elif key == "ysp_relay":
            out[key] = as_bool(value)
        elif key == "ysp_plain":
            # 央视频分片直连时降成 http：老旧电视盒子的 TLS 栈握手不了，
            # 而 CDN 的 http / https 返回同一份字节。面板可随时关掉。
            out[key] = as_bool(value)
        elif key == "fly_logo":
            # 飞牛影视的台标开关。它的服务端拉图标、且不接私网地址，
            # 局域网订阅写本机 /logo 就全是灰块。开了之后把 tvg-logo 换成
            # 已验证的公网图床直链。默认关：其他播放器用本机图更稳。
            out[key] = as_bool(value)
        elif key == "warm_next":
            # 换台预热（只对央视频源生效）：提前取下一个台的票和清单。默认关，
            # 每次预热约多花 1 票 + 1 次清单，出口吃紧时会更快撞限流。
            out[key] = as_bool(value)
        elif key == "migu_enabled":
            out[key] = as_bool(value)
        elif key == "migu_h265":
            out[key] = as_bool(value)
        elif key == "migu_client_dispatch":
            out[key] = as_bool(value)
        elif key == "migu_edge_dispatch":
            out[key] = as_bool(value)
        elif key in ("kids_enabled", "kids_cartoons"):
            # 少儿模块：主开关 + 动画轮播子开关。都缺省视为开。
            out[key] = as_bool(value)
        elif key == "pes_enabled":
            # 「聚合源-优选IP」扫描源开关。默认关，由用户在面板手动开启。
            out[key] = as_bool(value)
        elif key == "migu_user_id":
            # 留空 = 清空账号（连同令牌一起，见 apply_settings）
            out[key] = str(value or "").strip()[:256]
        elif key == "migu_token":
            # 留空 = 不修改（令牌不回传给面板，前端框始终是空的）。
            # 要清空账号就把 migu_user_id 留空，那边会连同令牌一起清掉。
            text = str(value or "").strip()[:256]
            if text:
                out[key] = text
        elif key == "migu_rate":
            try:
                rate = int(value)
            except (TypeError, ValueError):
                continue
            if rate in (2, 3, 4, 7, 9):
                out[key] = rate
        elif key == "migu_refresh":
            try:
                num = float(value)
            except (TypeError, ValueError):
                continue
            if num == num:
                out[key] = min(1440.0, max(1.0, num))
        elif key in ("region", "isp"):
            # 空串是有效值：表示「回到自动识别」。非空则归一化成拼音代码，
            # 认不出来就丢掉这一项（别把半截输入写进 panel.json 让采集去猜）。
            text = str(value or "").strip().lower()
            if not text:
                out[key] = ""
            else:
                from .region import ISP_NAMES, PROVINCES, isp_of, province_of

                if key == "region":
                    code = province_of(text)
                    if code in PROVINCES:
                        out[key] = code
                else:
                    code = isp_of(text) or text
                    if code in ISP_NAMES:
                        out[key] = code
        elif key in PANEL_BOUNDS:
            try:
                num = float(value)
            except (TypeError, ValueError):
                continue
            if num != num:  # NaN
                continue
            low, high = PANEL_BOUNDS[key]
            num = max(low, min(high, num))
            out[key] = int(round(num)) if key == "cache_mb" else round(num, 2)
    return out


def write_panel(path: Path, values: dict) -> dict:
    """合并写入并返回完整内容。"""
    path = Path(path)
    merged = read_panel(path)
    merged.update(coerce_panel(values))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass
    return merged


@dataclass(slots=True)
class Settings:
    root: Path
    data: dict = field(default_factory=dict)
    channels_file: Path = field(default_factory=lambda: Path("config/channels.txt"))
    sources_file: Path = field(default_factory=lambda: Path("config/sources.toml"))
    # 面板上改过的项（panel.json），优先级高于 config.toml 与环境变量
    panel: dict = field(default_factory=dict)
    panel_path: Path = field(default_factory=lambda: Path("config/panel.json"))
    # 本次加载时把旧的默认频道模板换成了新版（只发生一次，用来打日志）
    channels_upgraded: bool = False
    config_upgraded: bool = False

    # ---- 便捷读取 ----
    def section(self, name: str) -> dict:
        v = self.data.get(name, {})
        return v if isinstance(v, dict) else {}

    def get(self, section: str, key: str, default=None):
        return self.section(section).get(key, default)

    def panel_get(self, key: str):
        return self.panel.get(key)

    @property
    def disabled_modules(self) -> list[str]:
        """面板上关掉的源模块名字。"""
        raw = self.panel_get("disabled_modules")
        if not isinstance(raw, list):
            return []
        return [str(x).strip() for x in raw if str(x).strip()]

    @property
    def main_exclude(self) -> list[str]:
        """不进主订阅的模块名（采集照常，仅主链接不输出）。"""
        raw = self.panel_get("main_exclude")
        if not isinstance(raw, list):
            return []
        return [str(x).strip() for x in raw if str(x).strip()]

    def main_included(self, name: str) -> bool:
        """这个模块/源是否进主订阅。缺省为真（保持旧行为）。"""
        return display_module(name) not in set(self.main_exclude)

    @property
    def custom_subs(self) -> list[dict]:
        """自选订阅预设列表（存 panel.json，面板可增删改）。"""
        raw = self.panel_get("custom_subs")
        if not isinstance(raw, list):
            return []
        return [dict(x) for x in raw if isinstance(x, dict)]

    @property
    def module_order(self) -> list[str]:
        """面板模块卡片的自定义顺序（panel.json 的 module_order）；空 = 默认顺序。"""
        raw = self.panel_get("module_order")
        if not isinstance(raw, list):
            return []
        return [display_module(str(x).strip()) for x in raw if isinstance(x, str) and str(x).strip()]

    @property
    def ysp_times(self) -> list[str]:
        """央视频独立更新时刻（``"HH:MM"`` 列表）。空 = 不独立，跟随全局全量更新。"""
        return _clean_times(self.panel_get("ysp_times"))

    @property
    def ysp_independent(self) -> bool:
        """央视频是否按独立时刻更新。开了之后全量更新不再重采央视频。"""
        return bool(self.ysp_times)

    @property
    def measure_times(self) -> list[str]:
        """真实抽测时刻（``"HH:MM"`` 列表）。空 = 关闭抽测。

        面板没存过这一项时（老配置/升级上来的）默认每天 02:00 抽一次，
        用来替代旧版「每 4 轮抽一次」——那个会在白天更新时把央视频打到 403。
        """
        raw = self.panel_get("measure_times")
        if raw is None:
            return ["02:00"]
        return _clean_times(raw)

    def module_disabled(self, name: str) -> bool:
        """这个源（或它所属的内置模块）是不是被面板关掉了。

        传进来的可以是底层源名（「官方直连」）也可以是展示模块名（「运营商官方源」），
        统一归一到展示名再判断：关掉一个内置模块，它下面所有源一起算关。
        一处判断同时管采集和订阅输出，不会出现「不采集了但列表里还在」的错位。
        """
        text = str(name or "").strip()
        if not text:
            return False
        return display_module(text) in set(self.disabled_modules)

    def module_ip_mode(self, name: str) -> str:
        """某模块的地址族三态。传入底层源名或展示模块名都行。

        优先级：panel.json 面板设置 > 模块专属环境变量 > 默认 auto。
        老用户没有这项配置时一律 auto，行为与升级前完全一致。
        """
        module = display_module(name)
        raw_map = self.panel_get("module_ip_mode")
        if isinstance(raw_map, dict) and module in raw_map:
            return coerce_ip_mode(raw_map.get(module), module)
        env_name = MODULE_IP_ENV.get(module)
        if env_name:
            raw = os.environ.get(env_name)
            if raw is not None and str(raw).strip():
                return coerce_ip_mode(raw, module)
        # 兼容上一版央视频的 HDIPTV_YSP_IPV4 / [ysp] ipv4 开关
        if module == "央视频" and self.ysp_ipv4:
            return "ipv4"
        return "auto"

    def module_ip_modes(self) -> dict[str, str]:
        """各模块的地址族三态，给面板回显 + 采集器读取用。"""
        from .kids import KIDS_MODULE

        names = list(BUILTIN_MODULES) + [KIDS_MODULE]
        return {name: self.module_ip_mode(name) for name in names}

    # ---- 常用项 ----
    @property
    def data_dir(self) -> Path:
        p = Path(self.get("app", "data_dir", "output"))
        return p if p.is_absolute() else self.root / p

    @property
    def user_agent(self) -> str:
        """取清单用的 UA。留空时回落到默认浏览器 UA，而不是空串。

        中转层替播放器取清单时也用这一个：留空会一路传到 ``urllib``，最后
        落成 ``qqlive``——那是央视频的客户端标识，聚合源看到它就 403。
        """
        return os.environ.get("HDIPTV_USER_AGENT") or self.get("fetch", "user_agent", "") or BROWSER_UA

    @property
    def timeout(self) -> float:
        return float(os.environ.get("HDIPTV_TIMEOUT") or self.get("fetch", "timeout", 8))

    @property
    def retries(self) -> int:
        return int(os.environ.get("HDIPTV_RETRIES") or self.get("fetch", "retries", 2))

    @property
    def proxy(self) -> str:
        return os.environ.get("HDIPTV_PROXY") or self.get("fetch", "http_proxy", "")

    @property
    def concurrency(self) -> int:
        return int(os.environ.get("HDIPTV_CONCURRENCY") or self.get("probe", "concurrency", 24))

    @property
    def sample_bytes(self) -> int:
        """每条流采样多少字节测速。

        256KB 在 4 Mbps 的 1080P 上只值半秒，测出来的是「这一瞬间的爆发速度」，
        上游偶尔快一下就会被当成好源；512KB 才接近真实吞吐。调小可以省时间，
        但代价是更容易把抖动当能力。
        """
        return int(os.environ.get("HDIPTV_SAMPLE_BYTES") or self.get("probe", "sample_bytes", 524288))

    @property
    def probe_timeout(self) -> float:
        """单条流探测的绝对时限（秒）。

        socket 超时只管「多久没数据」，管不住「一直慢慢挤数据」。后者会让
        整轮更新无限期挂住，所以这里给每条流一个总时限。
        """
        return float(os.environ.get("HDIPTV_PROBE_TIMEOUT") or self.get("probe", "timeout", 15))

    @property
    def probe_budget(self) -> float:
        """整批探测的总预算（秒）。到点就用已回来的结果收工。"""
        return float(os.environ.get("HDIPTV_PROBE_BUDGET") or self.get("probe", "budget", 210))

    @property
    def official_timeout(self) -> float:
        """运营商官方源单条探测的时限（秒）。

        这类源是本省边缘，实测正常 0.1~0.2 秒就回 200。挂着 10 秒的话，一条连不
        通的地址就要白等 10 秒；143 条串行排下来是半小时，面板上看着就像卡死。
        """
        raw = os.environ.get("HDIPTV_OFFICIAL_TIMEOUT") or self.get("probe", "official_timeout", 5)
        try:
            return min(30.0, max(1.0, float(raw)))
        except (TypeError, ValueError):
            return 5.0

    @property
    def official_tries_per_channel(self) -> int:
        """同一个台最多探几条官方地址。探通一条就算这组可用，其余继承结论当备用。"""
        raw = os.environ.get("HDIPTV_OFFICIAL_TRIES") or self.get(
            "probe", "official_tries_per_channel", 2
        )
        try:
            return max(1, min(4, int(raw)))
        except (TypeError, ValueError):
            return 2

    @property
    def official_timeout_streak(self) -> int:
        """连续几条超时就判定「这条网不通」，跳过剩余官方源。

        只认超时，不认 403/404：后者是「这个台没了」，不是「整条网不通」，
        拿去熔断会把能用的台一起丢掉。
        """
        raw = os.environ.get("HDIPTV_OFFICIAL_TIMEOUT_STREAK") or self.get(
            "probe", "official_timeout_streak", 5
        )
        try:
            return max(2, min(30, int(raw)))
        except (TypeError, ValueError):
            return 5

    @property
    def speed_ratio(self) -> float:
        """实测速率要打到「该档画质所需带宽」的几成才算可用。

        0.5 太松：1080P 只要 2 Mbps 就放行，而它真要 4 Mbps 才连续播，结果就是
        播几秒卡一下。0.7 是留了线路波动余量的值——再往上会把「刚好够」的源全
        砍光，那些源白天其实能看。夹在 0.3~1.0 之间，防止配错成 0 或 5。
        """
        raw = os.environ.get("HDIPTV_SPEED_RATIO") or self.get("probe", "speed_ratio", 0.7)
        try:
            return min(1.0, max(0.3, float(raw)))
        except (TypeError, ValueError):
            return 0.7

    @property
    def min_speed_mbps(self) -> float:
        return float(os.environ.get("HDIPTV_MIN_SPEED") or self.get("probe", "min_speed_mbps", 0.8))

    @property
    def min_height(self) -> int:
        return int(os.environ.get("HDIPTV_MIN_HEIGHT") or self.get("probe", "min_height", 720))

    @property
    def max_height(self) -> int:
        """画质上限。默认 2160：芒果、浙江广电这些官方源常常只给 4K 一路，
        卡在 1080 会把唯一可用的地址整条丢掉，然后退到 1 Mbps 的中转空壳上。
        环境变量 ``HDIPTV_MAX_HEIGHT`` 优先级最高，compose 里写了就以它为准。
        """
        return int(os.environ.get("HDIPTV_MAX_HEIGHT") or self.get("probe", "max_height", 2160))

    @property
    def max_per_channel(self) -> int:
        return int(os.environ.get("HDIPTV_MAX_PER_CHANNEL") or self.get("probe", "max_per_channel", 4))

    @property
    def lines_per_channel(self) -> int:
        """订阅列表里每个台写几行。

        默认 1：VLC 这类播放器不会按台名归并，写几条就列几行，看上去就是一排
        重复台。备用线路仍然保留在 result.json 里，想手动切线路的调大这个值。
        """
        raw = os.environ.get("HDIPTV_LINES_PER_CHANNEL") or self.get("output", "lines_per_channel", 1)
        try:
            return max(1, min(8, int(raw)))
        except (TypeError, ValueError):
            return 1

    @property
    def allow_unknown(self) -> bool:
        return bool(self.get("probe", "allow_unknown_resolution", False))

    # ---- 第三方聚合源专属门槛（v0.11.37 起，比全局门槛宽松） ----
    # 聚合源是外部公开清单：很多台只有 720P / 480P 甚至不标分辨率，线路速率也
    # 普遍低于官方源。套全局 720P + 0.7 比例门槛会把大半频道整台筛没，只剩几个台。
    # 这里单独放宽：排序仍按画质/速率排，慢的只当备用线路，不会顶掉好线路。
    def _agg_num(self, env: str, key: str, default, cast):
        raw = os.environ.get(env)
        if raw is None or not str(raw).strip():
            raw = self.get("probe", key, default)
        try:
            return cast(raw)
        except (TypeError, ValueError):
            return cast(default)

    @property
    def agg_allow_unknown(self) -> bool:
        """聚合源允许分辨率未知的流（默认允许）。"""
        raw = os.environ.get("HDIPTV_AGG_ALLOW_UNKNOWN")
        if raw is not None and str(raw).strip():
            return as_bool(raw)
        return as_bool(self.get("probe", "agg_allow_unknown_resolution", True))

    @property
    def agg_min_height(self) -> int:
        """聚合源画质下限（默认 480P；全局是 720P）。"""
        raw = self._agg_num("HDIPTV_AGG_MIN_HEIGHT", "agg_min_height", 480, float)
        return max(0, int(raw))

    @property
    def agg_min_speed_mbps(self) -> float:
        """聚合源最低速率（默认 0.3 Mbps；全局是 0.8）。"""
        raw = self._agg_num("HDIPTV_AGG_MIN_SPEED", "agg_min_speed_mbps", 0.3, float)
        return max(0.0, raw)

    @property
    def agg_speed_ratio(self) -> float:
        """聚合源速率门槛占该档画质所需带宽的比例（默认 0.35；全局是 0.7）。"""
        raw = self._agg_num("HDIPTV_AGG_SPEED_RATIO", "agg_speed_ratio", 0.35, float)
        return min(1.0, max(0.15, raw))

    @property
    def agg_max_per_channel(self) -> int:
        """聚合源每个频道保留几条线路（默认 6；全局是 4）。"""
        raw = self._agg_num("HDIPTV_AGG_MAX_PER_CHANNEL", "agg_max_per_channel", 6, int)
        return max(1, min(16, raw))

    @property
    def agg_concurrency(self) -> int:
        """聚合源探测并发（默认 48；全局是 24）。一千多条候选按 24 并发跑不完预算。"""
        raw = self._agg_num("HDIPTV_AGG_CONCURRENCY", "agg_concurrency", 48, int)
        return max(1, min(128, raw))

    @property
    def agg_probe_budget(self) -> float:
        """聚合源探测预算保底（秒，默认 360；全局总预算 210 会被一千多条撑满）。"""
        raw = self._agg_num("HDIPTV_AGG_PROBE_BUDGET", "agg_probe_budget", 360.0, float)
        return max(0.0, raw)

    @property
    def failover(self) -> bool:
        """一个台有多条线路时，是否启用「单地址多线路自动切换」。

        开：列表里写 ``/live/c:<台名>.m3u8``，中转层内部按顺序换线路，
        播放器只认一个地址，一条被上游拒了也不会「无法播放」。
        关：退回每台一条直连地址（旧行为），排查「到底哪条线路有问题」时用。
        """
        raw = os.environ.get("HDIPTV_FAILOVER")
        if raw is not None and str(raw).strip():
            return as_bool(raw)
        return as_bool(self.get("output", "failover", True))

    @property
    def auto_switch(self) -> bool:
        """播放中是否允许自动换源（切到这个台的下一条线路）。

        开（默认）：一条线路被上游拒、或者清单不往前滚，就换下一条。一个台挂了
        替补，用户不用手动切。

        关：固定用排序第一的那条，取不到就如实报错，不再自己跳。线路之间来回
        跳（两条都有问题、或者判定过严）时用它先把画面稳下来；也用来定位「到底
        是哪条线路在坏」。

        关掉不影响「换票重取」：同一个地址重试还是照常，只是不再换到别的地址。

        优先级：面板 > 环境变量 > 配置文件。面板排第一是因为这个开关是给「正在
        卡着看的人」用的——他点了要立刻见效，不能被部署时写的环境变量压回去。
        """
        panel = self.panel_get("auto_switch")
        if panel is not None:
            return as_bool(panel)
        raw = os.environ.get("HDIPTV_AUTO_SWITCH")
        if raw is not None and str(raw).strip():
            return as_bool(raw)
        return as_bool(self.get("relay", "auto_switch", True))

    @property
    def pad_mode(self) -> str:
        """垫片清单给谁用：auto = 只对 VLC/libVLC 内核；on = 所有播放器都给；
        off = 不给。

        auto 是默认，观屿/Ceau 这类基于 libVLC 的播放器 UA 带 VLC 字样，会被自动
        识别。万一某个播放器的 UA 认不出来，把它设成 on 强制验证；设 off 可随时
        退回原清单。环境变量优先于配置文件，改完重启生效。
        """
        raw = os.environ.get("HDIPTV_PAD_MODE")
        if raw is not None and str(raw).strip():
            value = str(raw).strip().lower()
        else:
            value = str(self.get("relay", "pad_mode", "auto")).strip().lower()
        return value if value in {"auto", "on", "off"} else "auto"

    @property
    def ysp_ipv4(self) -> bool:
        """央视频取清单是否强制走 IPv4（默认关）。

        只在「NAS 的 IPv6 出口被央视频 CDN 拉黑、IPv4 正常」时打开。
        作用于央视频的换票和取清单两处请求；其它源、播放器直连分片都不受影响。
        环境变量优先于配置文件，改完重启生效。
        """
        raw = os.environ.get("HDIPTV_YSP_IPV4")
        if raw is not None and str(raw).strip():
            return as_bool(raw)
        return as_bool(self.get("ysp", "ipv4", False))

    @property
    def ysp_relay(self) -> bool:
        """央视频分片是否经本机转发（默认**开**）。

        2026-11-26 用户现场四端对比（手机自研播放器 / 观屿 TV / 电视自研播放器 /
        观屿播放器，同一台设备）：

            分片直连 → 立刻被拒，卡顿、无法播放
            经本机转发 → 稳定播放

        原因不在「播放器差」，而在**换地址族的能力只存在于本机这一层**：同一个
        分片地址，v4 能取、v6 回 403（实测裸连接在 v6 上无论带什么头都 403），
        我们的 HttpClient 有「族记忆 + 403 自动换族」，播放器没有——它按系统
        偏好建连，落到被拒的那一族就一路 403，用户看到的就是「刚开播就限流」。

        代价是那台设备自己替这一路流做一次转发（1080p 约 2~4 Mbps）。这是
        单人观看的量，家庭宽带完全吃得下，换来的是「打开就能播」。

        面板 > 默认开。关掉才回到「播放器直连 CDN」的老行为。
        """
        panel = self.panel_get("ysp_relay")
        if panel is not None:
            return as_bool(panel)
        raw = os.environ.get("HDIPTV_YSP_RELAY")
        if raw is not None and str(raw).strip():
            return as_bool(raw)
        return as_bool(self.get("ysp", "relay", True))

    @property
    def ysp_plain(self) -> bool:
        """央视频分片直连时是否降成 http（默认开）。

        电视盒子的 TLS 栈普遍很旧（根证书缺失、系统时间不对），直连 https 分片
        一律报「网络连接错误」；实测央视频 CDN 的 http 与 https 返回同一份字节，
        所以把分片降成 http 给播放器直连——不占 NAS 带宽，也不会因为本机高频
        取分片被平台回 403。

        只有面板自身是 http 时才会降级（https 面板会被混合内容拦掉）。CDN 以后
        若关掉 http，面板上关掉这个开关即可立刻回到 https。
        面板 > HDIPTV_YSP_PLAIN > [ysp] plain > 默认开。
        """
        panel = self.panel_get("ysp_plain")
        if panel is not None:
            return as_bool(panel)
        raw = os.environ.get("HDIPTV_YSP_PLAIN")
        if raw is not None and str(raw).strip():
            return as_bool(raw)
        return as_bool(self.get("ysp", "plain", True))

    @property
    def fly_logo(self) -> bool:
        """局域网订阅要不要把台标换成公网直链（默认关）。

        只为一件事存在：**飞牛影视**的台标是它自己的服务端去拉的，而且不接
        私网地址。用 ``http://192.168.x.x:9797/.../playlist.m3u`` 加订阅时，
        图标全是灰块——地址没错、图也没错，是它不拉私网图。

        打开后 ``tvg-logo`` 换成已经验证过有图的公网图床直链，飞牛就能显示；
        播放地址不受影响，仍在局域网。代价是台标依赖公网图床，且地方台覆盖
        只有两成左右（央视、卫视基本齐全）。

        没开飞牛影视的不要开：本机 ``/logo`` 图更全，也不依赖外网。
        面板 > HDIPTV_FLY_LOGO > [output] fly_logo > 默认关。
        """
        panel = self.panel_get("fly_logo")
        if panel is not None:
            return as_bool(panel)
        raw = os.environ.get("HDIPTV_FLY_LOGO")
        if raw is not None and str(raw).strip():
            return as_bool(raw)
        return as_bool(self.get("output", "fly_logo", False))

    @property
    def warm_next(self) -> bool:
        """换台时是否预热「下一个央视频台」（默认关，只对央视频源生效）。

        换到一个没人看过的台，第一份清单要现换票再取，两个串行往返加上播放器
        取首片、初始化解码器，就是换台那 1 秒。提前替下一个台把票据和清单取好，
        换过去时第一份清单直接命中缓存，省掉服务端那两个往返。

        代价是多花出口配额：每次成功换台约多 1 张票 + 1 次清单。出口本来就吃紧
        （按地址限流）时这笔开销会放大，所以 2026-12-16 起默认关。开关在面板
        「订阅地址 · 飞牛影视台标」下方，勾选即时生效并随订阅地址即时更新。

        优先级：面板 > HDIPTV_WARM_NEXT > [relay] warm_next > 默认关。
        面板排最前，否则 compose 默认注入的 HDIPTV_WARM_NEXT=0 会把面板的勾废掉。
        """
        panel = self.panel_get("warm_next")
        if panel is not None:
            return as_bool(panel)
        raw = os.environ.get("HDIPTV_WARM_NEXT")
        if raw is not None and str(raw).strip():
            return as_bool(raw)
        return as_bool(self.get("relay", "warm_next", False))

    @property
    def public_url(self) -> str:
        """对外地址。面板里填过就用面板的，其次环境变量，最后配置文件。

        留空时由服务端按请求的 Host / X-Forwarded-Host 现算，反代场景不用手改。
        """
        panel = self.panel_get("public_url")
        if panel is not None:
            return str(panel).strip().rstrip("/")
        return (os.environ.get("PUBLIC_URL") or self.get("output", "public_url", "")).strip().rstrip("/")

    @property
    def auto_region(self) -> bool:
        """是否按本机宽带省份自动接入本省运营商单播清单。

        面板开关优先，其次 ``HDIPTV_AUTO_REGION``，最后 config.toml；默认开。
        面板里存过一次值（哪怕是关）就以它为准，免得容器环境变量把用户
        在面板上的选择又顶回去。
        """
        panel = self.panel_get("auto_region")
        if panel is not None:
            return as_bool(panel)
        raw = os.environ.get("HDIPTV_AUTO_REGION")
        if raw is not None and str(raw).strip():
            return as_bool(raw)
        return as_bool(self.get("update", "auto_region", True))

    @property
    def region_hint(self) -> str:
        """手动指定省份（拼音，如 ``hubei``）。优先级：面板 > 环境变量 > config.toml。

        面板里存空串表示「回到自动识别」，所以必须用 ``is not None`` 判断，
        不能用 ``or``——否则用户主动选回「自动」会被环境变量顶回去。
        """
        panel = self.panel_get("region")
        if panel is not None:
            return str(panel).strip().lower()
        return (os.environ.get("HDIPTV_REGION") or self.get("output", "region", "")).strip().lower()

    @property
    def isp_hint(self) -> str:
        """手动指定运营商：``mobile`` / ``telecom`` / ``unicom`` / ``broadnet``。

        优先级同 ``region_hint``：面板 > 环境变量 > config.toml，空串=自动识别。
        """
        panel = self.panel_get("isp")
        if panel is not None:
            return str(panel).strip().lower()
        return (os.environ.get("HDIPTV_ISP") or self.get("output", "isp", "")).strip().lower()

    @property
    def secret(self) -> str:
        """访问密码：URL 里的一段必填路径。

        设了之后所有地址都得带它（``/密码/playlist.m3u``、``/密码/live/x.m3u8``），
        不带或带错一律回「身份认证失败」，连面板首页都进不去。留空 = 不设密码，
        行为和以前完全一样。

        优先级：面板 > 环境变量 ``HDIPTV_SECRET`` > config.toml ``[output] secret``。
        面板改的落在 ``config/panel.json``（已在 .gitignore 里），刷新镜像不会丢，
        也不会跟着仓库走；忘了密码就删掉这一行，或把 panel.json 里的 secret 删掉。
        """
        panel = self.panel_get("secret")
        if panel is not None:
            return str(panel).strip().strip("/")
        raw = (os.environ.get("HDIPTV_SECRET") or self.get("output", "secret", "") or "").strip()
        return raw.strip("/")

    @property
    def epg_url(self) -> str:
        panel = self.panel_get("epg_url")
        if panel is not None:
            return str(panel).strip()
        return str(self.get("output", "epg_url", "") or "").strip()

    @property
    def logo_base(self) -> str:
        """台标基地址。留空时由 ``_playlist`` 按请求 Host 现推。

        为什么需要单独配一个：飞牛影视这类客户端**由服务端去拉台标**，而且
        不接私网地址（SSRF 防护）。所以用局域网 IP 加订阅时，台标地址是
        ``http://192.168.x.x:9797/logo/...``，它一张都不取，列表全是灰块；
        换成公网 https 域名就正常。

        填这个就等于「台标走公网域名、播放走局域网」，两边各走各的：
        台标不过几兆，绕一圈无所谓；播放是 1080P 持续流量，必须留在内网。
        填服务根地址即可，``/logo`` 和密码段由服务端补。
        """
        panel = self.panel_get("logo_base")
        if panel is not None:
            return str(panel).strip().rstrip("/")
        return str(self.get("output", "logo_base", "") or "").strip().rstrip("/")

    @property
    def epg_source(self) -> str:
        panel = self.panel_get("epg_source")
        if panel is not None:
            return str(panel).strip()
        return str(self.get("epg", "source", DEFAULT_EPG_SOURCE) or "").strip()

    @property
    def epg_ttl_hours(self) -> float:
        return float(os.environ.get("HDIPTV_EPG_TTL_HOURS") or self.get("epg", "ttl_hours", 6))

    @property
    def playlist_ttl(self) -> float:
        """清单预取间隔（秒）。

        有人在看某个台时，后台每隔这么久替播放器去上游要一次新清单，播放器来请求
        就直接读内存。调小=更实时但更费出口配额，调大=省配额但滞后半拍。

        名字沿用 ``playlist_ttl``，是为了让已经在用的 panel.json / config.toml
        不用改；它早就不表示「清单缓存多久」了。
        """
        panel = self.panel_get("playlist_ttl")
        raw = panel if panel is not None else self.get("relay", "playlist_ttl", 5.0)
        try:
            # 下限 1 秒：比上游滚片（5 秒一片）还勤的请求有一半是重复拿到同一份
            # 清单，纯烧出口配额，反而是把自己打进限流的动作。
            return max(1.0, float(raw))
        except (TypeError, ValueError):
            return 5.0

    @property
    def relay_cache_mb(self) -> float:
        """分片中转缓存上限（MB）。多客户端共用一个缓存，越小越容易被上游限流。"""
        panel = self.panel_get("cache_mb")
        raw = panel if panel is not None else os.environ.get("HDIPTV_RELAY_CACHE_MB") or self.get("relay", "cache_mb", 96)
        try:
            return max(0.0, float(raw))
        except (TypeError, ValueError):
            return 96.0

    @property
    def hidden(self) -> list[str]:
        """面板里隐藏掉的频道名。

        隐藏只影响对外输出（订阅列表 / txt / JSON），原始采集结果照旧保留在
        result.json 里——这样点一下「恢复」就回来了，不用重新跑一轮更新。
        """
        panel = self.panel.get("hidden")
        if panel is not None:
            return clean_names(panel)
        return clean_names(self.get("output", "hidden", []))

    @property
    def play_mode(self) -> str:
        """播放方式：``direct``（清单本机下发、分片直连 CDN）或 ``proxy``（全转发）。

        实测只有 direct 能稳定播：全转发时本机去拉分片会被平台当成异常流量回 403，
        而播放器自己直连带着 TLS 会话复用，反而没事。留在面板上是因为个别
        播放器/网络环境可能需要退回全转发。
        """
        panel = self.panel_get("play_mode")
        raw = panel if panel is not None else os.environ.get("HDIPTV_PLAY_MODE") or self.get("relay", "mode", "direct")
        text = str(raw or "").strip().lower()
        return text if text in ("direct", "proxy") else "direct"

    # ---- 少儿频道 ----
    @property
    def has_kids_section(self) -> bool:
        """完整项目配置才注入少儿采集源；最小测试配置保持零额外请求。

        和 [migu] 同样的约定：新模板自带 [kids]，老配置由升级补上。
        """
        return "kids" in self.data

    # ---- 咪咕视频 ----
    @property
    def has_migu_section(self) -> bool:
        """配置文件里有没有 [migu] 段。新模板自带，旧配置由升级补上。

        自建的最小配置（测试、精简部署）没有这一段，就不会凭空多一路网络采集。
        """
        return "migu" in self.data

    @property
    def migu_enabled(self) -> bool:
        """是否启用咪咕线路。面板开关优先，其次环境变量，最后配置文件。"""
        panel = self.panel_get("migu_enabled")
        if panel is not None:
            return as_bool(panel)
        raw = os.environ.get("HDIPTV_MIGU_ENABLED")
        if raw is not None and str(raw).strip():
            return as_bool(raw)
        return as_bool(self.get("migu", "enabled", True))

    @property
    def pes_enabled(self) -> bool:
        """「聚合源-优选IP」（iptvs.pes.im 扫描源池）是否启用。

        默认关：这批 host 是全网扫描到的野生源，不是公开授权源，可用率约一成，
        每轮更新还会多 1~2 分钟。由用户在面板「第三方聚合源 · 配置」里手动开启。
        优先级：面板 > HDIPTV_PES_ENABLED > [pes] enabled > 默认关。
        """
        panel = self.panel_get("pes_enabled")
        if panel is not None:
            return as_bool(panel)
        raw = os.environ.get("HDIPTV_PES_ENABLED")
        if raw is not None and str(raw).strip():
            return as_bool(raw)
        return as_bool(self.get("pes", "enabled", False))

    def _kids_value(self, panel_key: str, env_key: str, section_key: str, default: bool):
        panel = self.panel_get(panel_key)
        if panel is not None:
            return as_bool(panel)
        raw = os.environ.get(env_key)
        if raw is not None and str(raw).strip():
            return as_bool(raw)
        return as_bool(self.get("kids", section_key, default))

    @property
    def kids_enabled(self) -> bool:
        """少儿频道专属订阅是否启用。默认开——它是新增的派生视图，不影响主订阅。"""
        return bool(self._kids_value("kids_enabled", "HDIPTV_KIDS_ENABLED", "enabled", True))

    @property
    def kids_cartoons(self) -> bool:
        """少儿订阅是否包含第三方动画轮播（内容适龄性由上游决定）。默认开。"""
        return bool(self._kids_value("kids_cartoons", "HDIPTV_KIDS_CARTOONS", "cartoons", True))

    def _migu_value(self, panel_key: str, env_key: str, section_key: str, default):
        panel = self.panel_get(panel_key)
        if panel is not None:
            return panel
        raw = os.environ.get(env_key)
        if raw is not None and str(raw).strip():
            return raw
        return self.get("migu", section_key, default)

    @property
    def migu_user_id(self) -> str:
        """咪咕账号 ID。只在本机参与换票，绝不进播放地址或日志。"""
        return str(self._migu_value("migu_user_id", "HDIPTV_MIGU_USER_ID", "user_id", "") or "").strip()

    @property
    def migu_token(self) -> str:
        return str(self._migu_value("migu_token", "HDIPTV_MIGU_TOKEN", "token", "") or "").strip()

    @property
    def migu_rate(self) -> int:
        """画质档位：2 标清 / 3 高清 / 4 蓝光 / 7 原画 / 9 4K。"""
        raw = self._migu_value("migu_rate", "HDIPTV_MIGU_RATE", "rate", 3)
        try:
            rate = int(raw)
        except (TypeError, ValueError):
            return 3
        return rate if rate in (2, 3, 4, 7, 9) else 3

    @property
    def migu_h265(self) -> bool:
        raw = self._migu_value("migu_h265", "HDIPTV_MIGU_H265", "h265", False)
        return as_bool(raw)

    @property
    def migu_client_dispatch(self) -> bool:
        """客户端就近取流（旧模式）：换票后把未跳转的调度地址 302 给播放器，
        由播放器自己跟多层 302 到边缘节点。原生播放器未必处理得好，默认关。
        """
        raw = self._migu_value("migu_client_dispatch", "HDIPTV_MIGU_CLIENT_DISPATCH",
                               "client_dispatch", False)
        return as_bool(raw)

    @property
    def migu_edge_dispatch(self) -> bool:
        """服务端解析一次 302、把真实节点交给播放器直连（默认开）。

        服务端只请求调度域名读一次 Location（这一步 NAS 出口不会被回 661），
        真实节点的清单/分片由播放器用自己网络取——这是咪咕在服务部署环境下
        能播的关键。关掉则回退到本机全程 relay 代取清单。
        """
        raw = self._migu_value("migu_edge_dispatch", "HDIPTV_MIGU_EDGE_DISPATCH",
                               "edge_dispatch", True)
        return as_bool(raw)

    @property
    def migu_refresh_minutes(self) -> float:
        """频道表刷新间隔（分钟）。播放地址是点播时现换的，与它无关。"""
        raw = self._migu_value("migu_refresh", "HDIPTV_MIGU_REFRESH", "refresh_minutes", 360)
        try:
            return min(1440.0, max(1.0, float(raw)))
        except (TypeError, ValueError):
            return 360.0

    @property
    def interval_hours(self) -> float:
        panel = self.panel_get("interval_hours")
        if panel is not None:
            try:
                return max(0.0, float(panel))
            except (TypeError, ValueError):
                pass
        return float(os.environ.get("HDIPTV_INTERVAL_HOURS") or self.get("update", "interval_hours", 6))

    @property
    def run_on_start(self) -> bool:
        return bool(self.get("update", "run_on_start", True))


def ensure_defaults(root: Path | str) -> list[str]:
    """把缺失的默认配置补进 <root>/config/，已有文件一律不动。

    针对的场景：Docker 把宿主机上的空目录挂到 /app/config，镜像里原来那份
    配置被整个遮住，程序起来发现频道模板为空，一声不响地产出空结果。
    """
    cfg_dir = Path(root) / DEFAULT_CONFIG_DIRNAME
    created: list[str] = []
    try:
        cfg_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return created

    for name in DEFAULT_FILES:
        target = cfg_dir / name
        if target.exists():
            continue
        source = DEFAULTS_DIR / name
        if not source.exists():
            continue
        try:
            shutil.copyfile(source, target)
        except OSError:
            continue
        created.append(name)
    return created


def load_settings(root: Path | str = ".", config_file: str | Path | None = None) -> Settings:
    root = Path(root).resolve()
    cfg_path = Path(config_file) if config_file else root / "config" / "config.toml"
    # 先就地把旧默认值改掉，再读进内存——挂载在宿主机的旧 config.toml 不会
    # 随镜像更新，不改的话「画质上限 1080」会一直把 4K 官方源整条挡掉。
    config_upgraded = upgrade_config(cfg_path)
    data: dict = {}
    if cfg_path.exists():
        with cfg_path.open("rb") as fp:
            data = tomllib.load(fp)
    settings = Settings(root=root, data=data)
    settings.channels_file = root / "config" / "channels.txt"
    settings.sources_file = root / "config" / "sources.toml"
    settings.panel_path = cfg_path.parent / PANEL_FILE
    settings.panel = coerce_panel(read_panel(settings.panel_path))
    settings.channels_upgraded = upgrade_channels(settings.channels_file)
    settings.config_upgraded = config_upgraded
    return settings


def upgrade_config(path: Path) -> bool:
    """就地把旧默认 config.toml 里「会挡住功能」的默认值改掉。

    整份替换会把用户的自定义（并发数、UA、分组）一起冲掉，所以只动具体的键。

    目前两处：

    * ``max_height = 1080`` → 2160。很多官方源只提供 4K 一路（芒果、浙江广电
      都是），上限卡在 1080 会把唯一可用的那条地址整条丢掉，然后退到公开列表里
      1 Mbps 的中转空壳上——湖南卫视卡顿的根源就是这里。
    * ``playlist_ttl = 2.5`` → 5.0。2.5 秒比上游滚片（5 秒一片）还勤，一半请求
      拿到的是同一份清单，纯烧出口配额；出口被按 IP 记账打到限流之后，换新票也
      全是 403。这条只在文件里还是旧默认值时改，面板上的值优先。
    * ``sample_bytes = 262144`` → 524288。256KB 在 4 Mbps 的 1080P 上只值半秒，
      测出来的是爆发速度，上游偶尔快一下就被当成好源——这正是「看着有码率、
      播起来还是卡」的来源之一。
    * ``budget = 180`` → 210。采样翻倍后每条流多读一倍数据，预算不跟着放宽，
      加严的代价就变成「排在后面的台根本没轮到探测」。
    """
    if not path.exists():
        return False
    try:
        current = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False

    original = current
    if "sample_bytes = 262144" in current:
        current = current.replace("sample_bytes = 262144", "sample_bytes = 524288", 1)
        # 行内注释里写着「（256KB）」，不改就成了自相矛盾的注释
        current = current.replace("（256KB）", "（512KB）", 1)
    if "budget = 180" in current:
        current = current.replace("budget = 180", "budget = 210", 1)
    if "max_height = 1080" in current:
        current = current.replace(
            "max_height = 1080",
            "max_height = 2160            # 画质上限：放开到 4K。官方源常常只有 4K 一路，\n"
            "                             # 卡在 1080 会把唯一可用的地址整条丢掉",
            1,
        )
    # 旧配置没有 [migu] 段：补一段默认值。这样升级后咪咕源会被注入，
    # 而自建的最小配置（本来就刻意不写这段）保持原样。
    # 用 [output] 作为「这是完整项目配置」的标记：最小测试/精简配置没有它。
    if "[output]" in current and "[migu]" not in current:
        current = current.rstrip() + """\n
[migu]
# 咪咕视频：央视/卫视等公开频道，播放时现换票，由播放器就近取流。
# 账号留空 = 游客（最高标清）；填了按账号权益给高清及以上。
enabled = true
user_id = ""
token = ""
rate = 3
h265 = false
edge_dispatch = true
client_dispatch = false
refresh_minutes = 360
"""
    # 旧配置没有 [kids] 段：补上默认开启的少儿模块。同样用 [output] 当
    # 「这是完整项目配置」的标记，最小测试配置不会被凭空塞进一路采集。
    if "[output]" in current and "[kids]" not in current:
        current = current.rstrip() + """\n
[kids]
# 少儿频道：独立采集 CCTV-14 / 咪咕少儿 / 聚合列表里的少儿台。
# 开启后作为「少儿频道」分组出现在同一条订阅地址里。
enabled = true
cartoons = true             # 第三方动画轮播（海绵宝宝等），内容由上游决定
"""
    if "playlist_ttl = 2.5" in current:
        current = current.replace(
            "# 上游清单只有 3 个分片，服务端会把它们攒成 8 片的窗口再发出去。\n",
            "",
            1,
        )
        current = current.replace(
            "playlist_ttl = 2.5",
            "# 上游 5 秒滚一片，5 秒取一次刚好贴着直播边缘；取更勤有一半是重复拿到\n"
            "# 同一份清单，白烧出口配额，反而把自己打成限流（平台按出口 IP 记账）。\n"
            "# 上游清单只列 3 片（约 16 秒），服务端会把它们攒成 6 片的窗口再发出去——\n"
            "# 上限卡在 CDN 留存（实测 11 片）的一半，再攒就会把已被回收的分片写进清单。\n"
            "playlist_ttl = 5.0",
            1,
        )

    # 0.11.23：换台预热改为默认关。旧模板里写的是 warm_next = true，宿主机那份
    # config.toml 不会随镜像更新，不迁这一刀代码里的新默认值根本轮不到生效。
    if "warm_next = true" in current:
        current = current.replace("warm_next = true", "warm_next = false", 1)

    if current == original:
        return False
    try:
        path.write_text(current, encoding="utf-8")
    except OSError:
        return False
    return True


# 旧版默认频道模板的特征行。只在这句还在时替换——用户自己改过的模板一定
# 删掉了它，绝不会被这段逻辑覆盖。
_OLD_CHANNEL_MARKERS = (
    "地方台、港澳台、体育赛事、平台直播都不在",
    "频道越少，每轮探测越快",
)


def upgrade_channels(path: Path) -> bool:
    """把「没改过的旧默认频道模板」换成新的。

    Docker 用户把 config/ 挂到宿主机后，镜像里的新模板再也进不去，光改代码
    等于没改：面板上照样少十几个台。这里只在文件仍然是旧默认模板时替换，
    用户自己加过台的（那几句注释早被删了）一律不动。
    """
    source = DEFAULTS_DIR / "channels.txt"
    if not source.exists() or not path.exists():
        return False
    try:
        current = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    if not any(marker in current for marker in _OLD_CHANNEL_MARKERS):
        return False
    try:
        shutil.copyfile(source, path)
    except OSError:
        return False
    return True


# 判断「这份 sources.toml 还是出厂的默认模板、没被人改过」。# 每次换主源，模板里的注释标题都会跟着变，这里把历史版本的特征行都列上，
# 命中任意一条就当成旧模板替换。新版自己的特征单独判，命中就绝不重复替换。
_OLD_SOURCES_MARKERS = (
    "静态开放源（主源）",            # 0.9.3：静态源当主源（移动专属，跨省/联通全 403）
    "静态开放源（默认关闭",          # 0.9.4：静态源关掉、央视频改回主源（仍会被按 IP 限流）
    "综合频道信息服务接口（主源）",   # 0.9.2 及更早：央视频全量 resolve，一次打五十多个请求
    "聚合源-多线路",                 # 0.9.5~0.9.8：只有公开聚合源，没有官方直连
    "官方直连",                      # 0.9.9~0.9.12：官方直连有了，但还没有本省运营商源
)
# 0.9.13：加上本省运营商官方源（移动/电信 IPTV 边缘），串行慢探、排在最前。
_NEW_SOURCES_MARKER = "运营商官方源"


def upgrade_sources(path: Path) -> bool:
    """把「没改过的旧默认采集源」换成当前版本的默认配置。

    ``ensure_defaults`` 只在文件不存在时才写，宿主机上早就存在的那份旧
    sources.toml 永远不会被换掉——用户删容器重建，起来的还是旧配置，
    表面上「重建了」实际什么都没变。这里补上这一刀。

    判断依据是模板里的注释标题：命中任一旧版特征、且不含新版特征，才替换。
    用户自己改动过源的（改过 channels、加了自己的源、删了这些注释），
    不会被误覆盖。
    """
    source = DEFAULTS_DIR / "sources.toml"
    if not source.exists() or not path.exists():
        return False
    try:
        current = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    if _NEW_SOURCES_MARKER in current:
        return False
    if not any(marker in current for marker in _OLD_SOURCES_MARKERS):
        return False
    try:
        shutil.copyfile(source, path)
    except OSError:
        return False
    return True


# 0.9.18 新增的两条公开转播源。宿主机上挂载的旧 sources.toml 不会随镜像
# 更新，光改仓库里的模板对老用户没用，所以这里做一次「增量追加」：
# 只加缺的那两条，用户自己写的东西一个字不动。
_PUBLIC_SOURCES_MARKER = "# hd-iptv: public-sources-v1"
_PUBLIC_SOURCES_NAMES = ("聚合源-公开转播", "聚合源-精简线路")
PUBLIC_SOURCES_BLOCK = """

# hd-iptv: public-sources-v1 —— 0.9.18 起新增的两条公开转播源。
# 这行是升级标记：看到它就说明这两条源已经处理过。之后你删掉它们、
# 或者改了别的配置，程序都不会再塞回来。
# ---------------- 公开转播源（全国可用，补充候选线路） ----------------
# HerbertHe/iptv-sources 的成品清单，按内容类型分组、不按省份组织。
# 代价：单个第三方站点维护，随时可能失效或夹广告；探测阶段会按画质和
# 速率筛，坏线路自动淘汰，匹配不上频道模板的条目会被丢掉。
[[source]]
name = "聚合源-公开转播"
type = "subscription"
urls = ["https://m3u.ibert.me/cn.m3u"]
enabled = true

[[source]]
name = "聚合源-精简线路"
type = "subscription"
urls = ["https://m3u.ibert.me/cn_p.m3u"]
enabled = true
"""


def append_public_sources(path: Path) -> bool:
    """老用户的 sources.toml 缺这两条源时，追加一次。

    ``upgrade_sources()`` 只在「整个文件还是出厂模板」时才整份替换；
    已经含「运营商官方源」的文件动不了。这里补上增量升级。

    标记的作用是「只处理一次」：用户后来主动删掉这两条源，不该在每次
    更新时又被强行加回来。所以有标记就不再追加，哪怕源已经不在了。
    """
    path = Path(path)
    if not path.exists():
        return False
    try:
        current = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    if _PUBLIC_SOURCES_MARKER in current:
        return False
    # 只对「还是出厂默认模板」的文件补源。自己写的一份精简 sources.toml
    # 不含这行特征，一个字都不动 —— 免得把用户没要的源硬塞进去。
    if _NEW_SOURCES_MARKER not in current:
        return False
    block = PUBLIC_SOURCES_BLOCK
    if any(name in current for name in _PUBLIC_SOURCES_NAMES):
        # 用户自己加过同名源：只补标记，不重复加
        block = f"\n{_PUBLIC_SOURCES_MARKER}（同名源已存在，未重复添加）\n"
    try:
        with path.open("a", encoding="utf-8") as fp:
            fp.write(block)
    except OSError:
        return False
    return block == PUBLIC_SOURCES_BLOCK


# v0.11.37 清理出厂模板里没用的 5 条占位/重复源：
#   - 本地源目录：和内置湖北移动清单重复
#   - 我的订阅：url 为空
#   - 示例：某省卫视 / 示例JSON接口 / 示例网页抽取：example.com 假地址的样板
# 只删「还是出厂原样」的块（同时命中源名与默认特征），用户改过的、自己加的源不动。
_PRUNE_SOURCES_MARKER = "# hd-iptv: prune-demo-sources-v1"
_PLACEHOLDER_SOURCES = {
    "本地源目录": 'path = "config/local"',
    "我的订阅": 'url = ""',
    "示例：某省卫视": "cdn.example.com",
    "示例JSON接口": "example.com/api/channels",
    "示例网页抽取": "example.com/live",
}


def prune_demo_sources(path: Path) -> bool:
    """从默认模板沿用的 sources.toml 里删掉 5 条占位源（只做一次）。

    宿主机挂载的旧 sources.toml 不会随镜像更新，所以这里在加载时就地清理。
    靠独立标记只跑一次：用户以后自己想加回来，不会被反复删掉。
    """
    path = Path(path)
    if not path.exists():
        return False
    try:
        current = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    if _PRUNE_SOURCES_MARKER in current:
        return False
    if _NEW_SOURCES_MARKER not in current:
        # 不是出厂模板（用户自建的精简配置）：一个字不动
        return False

    lines = current.splitlines()
    starts = [i for i, line in enumerate(lines) if line.strip() == "[[source]]"]
    drop = [False] * len(lines)
    removed = 0
    for n, i in enumerate(starts):
        j = starts[n + 1] if n + 1 < len(starts) else len(lines)
        block = "\n".join(lines[i:j])
        match = re.search(r'^name\s*=\s*"([^"]+)"', block, re.M)
        name = match.group(1) if match else ""
        sig = _PLACEHOLDER_SOURCES.get(name)
        if not sig or sig not in block:
            continue
        # 连块上方紧挨着的注释一起删掉，避免留下无主的说明文字
        start = i
        k = i - 1
        while k >= 0 and lines[k].lstrip().startswith("#"):
            start = k
            k -= 1
        for idx in range(start, j):
            drop[idx] = True
        removed += 1

    if removed:
        kept: list[str] = []
        for idx, line in enumerate(lines):
            if drop[idx]:
                continue
            # 连续空行压成一个
            if not line.strip() and kept and not kept[-1].strip():
                continue
            kept.append(line)
        body = "\n".join(kept).rstrip()
        text = (
            body
            + "\n\n"
            + f"{_PRUNE_SOURCES_MARKER} —— v0.11.37 起清掉出厂模板里没用的占位源"
            + "（本地源目录 / 我的订阅 / 三个示例），标记后不再重复处理。\n"
        )
    else:
        text = current.rstrip() + f"\n\n{_PRUNE_SOURCES_MARKER}\n"
    try:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    except OSError:
        return False
    return removed > 0
