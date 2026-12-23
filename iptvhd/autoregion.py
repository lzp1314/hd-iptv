"""按宽带所在省份，自动挂一份本省运营商的单播清单。

公开源那几份清单是全国通用的，但央视频要现换票、第三方转播站会夹广告；
真正稳的是自家宽带的 IPTV 边缘。项目内置的那份只服务湖北移动，外地用户
以前得自己去找清单、自己写 sources.toml。这里把这一步自动化。

几条刻意守住的边界：

* **清单运行时拉，不打包进仓库** —— 上游 ``xisohi/CHINA-IPTV`` 没有 LICENSE。
* **只认 http(s) 公网单播** —— 组播（rtp/udp）、别人路由器里的
  ``192.168.x`` udpxy 地址、只有频道名的占位清单全部丢掉，不留灰台。
* **湖北移动默认关闭** —— 项目已内置 91 台的完整清单，自动再拉一份重复的没意义；
  所以湖北移动下本省官方源默认关闭，但面板开关可手动打开（打开后照常拉公开库）。
* **采集流程之外不联网** —— ``load_sources()`` 只看本地缓存文件在不在；
  真正去拉清单只在 ``run_update()`` 开头调一次 ``refresh()``，且有 24h 缓存。
  这样测试、面板、CLI 都不会因为打开这个功能而多一次外网请求。
* **失败一律静默** —— 上游挂了/没这份清单/网络不通，只写一行日志，
  其余源照常采集，绝不把整轮更新拖垮。
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from . import region
from .collectors import parse_list
from .ispcheck import fetch_list, is_private_host, parse_endpoints
from .normalize import ChannelMatcher, load_channels

AUTO_SOURCE_NAME = "本省自动源"

# 项目已内置湖北移动的运营商官方源（91 台），公开库那份 hubei/mobile.txt 与它
# 覆盖同一套央视/卫视。湖北移动下本省官方源默认关闭、但允许手动打开。
DEFAULT_OFF_REGION = ("hubei", "mobile")

CACHE_DIR = "auto-region"
CACHE_TTL = 24 * 3600.0        # 清单一天拉一次就够，地址不会天天变
MAX_ENTRIES = 80               # 慢探一条要 1.2 秒，别让一轮采集被本省清单拖到超时

# 省/运营商这种东西几乎不会变，而 region.json 是给面板显示用的、只缓存一天。
# 这里放宽到一年：容器长期不重启时，自动源不该因为面板缓存过期就失效。
_REGION_CACHE_TTL = 365 * 86400.0

_PRIVATE_HOST = re.compile(
    r"^(?:"
    r"localhost|0\.|127\.|10\.|192\.168\.|169\.254\.|"
    r"172\.(?:1[6-9]|2\d|3[01])\.|"
    r"::1|fe[89ab]|f[cd]"      # IPv6 本地 / 链路本地 / 唯一本地
    r")"
)


def _public_host(host: str) -> bool:
    host = (host or "").strip().lower().strip("[]")
    if not host:
        return False
    if host.startswith("[") or ":" in host:
        # IPv6 公网边缘（2409:...）要留着，湖北移动那类就是这种
        return not _PRIVATE_HOST.match(host)
    if _PRIVATE_HOST.match(host):
        return False
    return True


def region_of(settings) -> tuple[str, str]:
    """拿到 (省份拼音, 运营商)。手动指定优先，其次读 region.json 缓存。

    不调用 ``region.detect()``：那会去查 IP 归属地接口，等于每次采集都联网，
    还可能因为接口抖动让整轮更新变慢。识别是服务端启动时后台做的。
    """
    province = region.province_of(settings.region_hint) or ""
    isp = region.isp_of(settings.isp_hint) or ""
    cached = region.read_cache(settings.data_dir, _REGION_CACHE_TTL) or {}
    province = province or str(cached.get("province") or "").strip().lower()
    isp = isp or str(cached.get("isp") or "").strip().lower()
    return province, isp


def cache_path(settings, province: str, isp: str) -> Path:
    return settings.data_dir / CACHE_DIR / f"{province}-{isp}.txt"


def clean_list(text: str, limit: int = MAX_ENTRIES, match=None) -> list[tuple[str, str]]:
    """把清单收敛成 (频道名, 公网 http(s) 地址)，去重并限量。

    ``parse_list`` 自动识别 m3u / txt；txt 解析器只收 http(s)/rtmp/rtsp，
    rtp://239.x 这类组播天然进不来，这里再补一道公网地址过滤。

    ``match`` 给了就只留能对上频道模板的名字。本省清单里往往大半是地方台，
    与其让它们进串行慢探（一条 1.2 秒）再被 ``_assign()`` 丢掉，不如在
    写缓存前就筛干净 —— 这也是「只补央视/卫视线路」这条选择的落点。
    """
    rows: list[tuple[str, str]] = []
    seen: set[str] = set()
    for stream in parse_list(text or ""):
        url = str(getattr(stream, "url", "") or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            continue
        try:
            host = urlsplit(url).hostname or ""
        except ValueError:
            continue
        if not _public_host(host) or url in seen:
            continue
        name = str(getattr(stream, "raw_name", "") or "").strip()
        # 名字里带逗号会破坏后面写回的 txt 格式
        name = re.sub(r"[\r\n,]", " ", name).strip()
        alt = str(getattr(stream, "alt_name", "") or "").strip()
        if match is not None and not (match(name) or (alt and match(alt))):
            continue
        seen.add(url)
        rows.append((name, url))
        if len(rows) >= limit:
            break
    return rows


def _channel_matcher(settings):
    """按频道模板构建名字匹配器；模板读不到返回 None（不过滤）。"""
    try:
        channels = load_channels(settings.channels_file)
        if not channels:
            return None
        return ChannelMatcher(channels)
    except Exception:                        # noqa: BLE001 - 模板异常不该拖垮采集
        return None


def _template_match(settings):
    """按频道模板给出「这个名字要不要留」的判断；模板读不到就不过滤。"""
    matcher = _channel_matcher(settings)
    if matcher is None:
        return None

    def match(name: str) -> bool:
        try:
            return matcher.match(name).channel is not None
        except Exception:                    # noqa: BLE001
            return False

    return match


def channel_names_of(settings, rows) -> list[str]:
    """把清单条目（名字, 地址）归一成模板里的频道名，供面板显示「覆盖哪些台」。"""
    matcher = _channel_matcher(settings)
    names: set[str] = set()
    for raw_name, _url in rows or []:
        name = str(raw_name or "").strip()
        if not name:
            continue
        if matcher is not None:
            try:
                hit = matcher.match(name)
            except Exception:                # noqa: BLE001
                hit = None
            if hit is not None and hit.channel is not None:
                names.add(hit.channel.name)
                continue
        names.add(name)
    return sorted(names)


def _serialize(rows: list[tuple[str, str]]) -> str:
    return "\n".join(f"{name},{url}" if name else url for name, url in rows) + "\n"


def _write(path: Path, rows: list[tuple[str, str]]) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(_serialize(rows), encoding="utf-8")
        tmp.replace(path)
        return True
    except OSError:
        return False


def _meta_path(settings, province: str, isp: str) -> Path:
    """和清单缓存放一起：记录最近一次拉取的结果与原因，面板要展示。"""
    return cache_path(settings, province, isp).with_suffix(".json")


def _write_meta(settings, province: str, isp: str, state: str, reason: str = "",
                entries: int = 0, channels: list[str] | None = None) -> None:
    if not province or not isp:
        return
    data = {
        "state": state,
        "reason": reason,
        "entries": int(entries),
        "channels": list(channels or []),
        "at": time.time(),
        "province": province,
        "isp": isp,
    }
    try:
        path = _meta_path(settings, province, isp)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def _read_meta(settings, province: str, isp: str) -> dict:
    try:
        data = json.loads(_meta_path(settings, province, isp).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _rows_of_cache(path: Path) -> list[tuple[str, str]]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    rows: list[tuple[str, str]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        name, sep, url = line.partition(",")
        if not sep or not url.strip():
            continue
        rows.append((name.strip(), url.strip()))
    return rows


def status(settings) -> dict:
    """当前「本省官方源」的状态，纯本地读取，不发网络。

    返回面板卡片要展示的全部信息：是否可用、省份/运营商、最近一次拉取结果与
    原因（``state`` / ``reason``）、接入了多少条线路、覆盖哪些台、缓存时间。
    状态文案由后端统一给，前端只按 ``state`` 决定颜色即可。
    """
    province, isp = region_of(settings)
    skip = _skip_reason(province, isp)
    meta = _read_meta(settings, province, isp) if (province and isp) else {}
    path = cache_path(settings, province, isp) if (province and isp) else None
    try:
        cache_ok = bool(path and path.exists() and path.stat().st_size > 0)
    except OSError:
        cache_ok = False
    rows = _rows_of_cache(path) if cache_ok else []
    if cache_ok:
        meta_channels = meta.get("channels")
        channels = (
            [str(x) for x in meta_channels if str(x).strip()]
            if isinstance(meta_channels, list) and meta_channels
            else channel_names_of(settings, rows)
        )
    else:
        channels = []
    updated_at = ""
    if cache_ok:
        try:
            updated_at = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        except OSError:
            updated_at = ""

    if not settings.auto_region:
        state, reason = "off", "自动按省取源已关闭（到面板打开后才会拉取）"
    elif skip:
        state, reason = "skip", skip
    elif default_off(settings, province, isp):
        state, reason = "default_off", DEFAULT_OFF_REASON
    elif not province or not isp:
        state, reason = "unknown", "还没识别出本机宽带（或服务刚启动），识别出来后下一轮生效"
    elif cache_ok:
        cached_state = str(meta.get("state") or "")
        state = "stale" if cached_state == "stale" else "ok"
        reason = str(meta.get("reason") or "")
    else:
        state = str(meta.get("state") or "none")
        reason = str(meta.get("reason") or "还没有拉取过，保存省份/运营商后点「更新此源」")
    if state in ("ok", "stale") and not cache_ok:
        # 清单缓存被清掉 / 换了目录：别再说「正常 0 条」
        state, reason = "none", "还没有拉取过，保存省份/运营商后点「更新此源」"
    if state == "skip" and not skip:
        # 旧版本把湖北移动的「默认关闭」记成了 skip：现在改成手动可开，
        # 别让旧元数据一直盖着，开启后应显示「还没拉取过」。
        state, reason = "none", "还没有拉取过，点「更新此源」即可拉取本省清单"

    return {
        "enabled": bool(settings.auto_region),
        "province": province,
        "isp": isp,
        "province_name": region.PROVINCES.get(province, ""),
        "isp_name": region.ISP_NAMES.get(isp, ""),
        "state": state,
        "reason": reason,
        "entries": len(rows) if cache_ok else 0,
        "channels": channels[:40],
        "channels_total": len(channels),
        "updated_at": updated_at,
        "cache": cache_ok,
        "skip_reason": skip,
    }


DEFAULT_OFF_REASON = "默认关闭：湖北移动已内置运营商源，本省这份与内置台重复，需要时可打开开关并保存"


def explicitly_on(settings) -> bool:
    """用户是否显式打开过本省官方源（面板保存开关时写入 panel.json）。"""
    raw = settings.panel_get("local_source_on")
    return raw is True or str(raw).strip().lower() in ("1", "true", "on", "yes")


def default_off(settings, province: str = "", isp: str = "") -> bool:
    """湖北移动下本省官方源默认关闭（可手动打开）；其它省份/运营商默认开启。"""
    if not province or not isp:
        province, isp = region_of(settings)
    return (province, isp) == DEFAULT_OFF_REGION and not explicitly_on(settings)


def _skip_reason(province: str, isp: str) -> str:
    # 湖北移动不再硬跳过：它只是默认关闭（见 default_off），面板可手动打开。
    if not province or not isp:
        return "还没识别出本机宽带（或服务刚启动），本轮跳过，识别出来后下轮生效"
    if isp == "broadnet":
        return "广电宽带没有公开单播清单，跳过"
    return ""


def refresh(settings, log=None, *, force: bool = False) -> Path | None:
    """必要时拉一次本省清单，落成本地缓存。只在 ``run_update()`` 里调用。

    ``force=True`` 时忽略 24h 缓存重新拉（面板给本省官方源点「更新源」时用）。
    返回可用的缓存路径；拉不到但有旧缓存时仍返回旧缓存（宁可用昨天的地址，
    也不要因为上游抖一下就把这一路源整个关掉）。
    """
    log = log or (lambda _m: None)
    if not settings.auto_region:
        log("[自动源] 自动按省取源已关闭")
        return None
    province, isp = region_of(settings)
    reason = _skip_reason(province, isp)
    if reason:
        log(f"[自动源] {reason}")
        _write_meta(settings, province, isp, "skip", reason)
        return None
    if default_off(settings, province, isp):
        # 湖北移动默认关闭：不联网，也不写 meta（保留用户手动打开后的历史状态）
        log("[自动源] 湖北移动已内置运营商源，本省官方源默认关闭（可在面板打开后手动更新）")
        return None

    path = cache_path(settings, province, isp)
    try:
        fresh = (not force) and path.exists() and path.stat().st_size > 0 and (
            time.time() - path.stat().st_mtime < CACHE_TTL
        )
    except OSError:
        fresh = False
    if fresh:
        return path

    # 采集流程里的一天一次，超时给短一点，别把整轮更新拖住（两个镜像各重试一次）
    text, state = fetch_list(province, isp, timeout=6.0)
    failure = ""
    failure_state = "fail"
    if state == "ok":
        match = _template_match(settings)
        rows = clean_list(text, match=match)
        if rows:
            channels = channel_names_of(settings, rows)
            if _write(path, rows):
                _write_meta(settings, province, isp, "ok", "", len(rows), channels)
                log(f"[自动源] {province}/{isp} 取到 {len(rows)} 条模板内频道入口，本轮慢探")
                return path
            failure = "清单写不进 output/（检查目录权限）"
            failure_state = "error"
            log(f"[自动源] {failure}")
        else:
            # 拉到了文件但过滤后为空：把原因说清楚，面板卡片直接显示
            public_eps = parse_endpoints(text, include_private=True, limit=2000)
            private_n = sum(1 for host, _port in public_eps if is_private_host(host))
            public_n = len(public_eps) - private_n
            if match is not None and public_n > 0:
                failure_state = "no_channel"
                failure = f"清单有 {public_n} 条公网地址，但频道都不在模板（央视/卫视）里"
            elif public_n > 0:
                failure_state = "no_address"
                failure = "清单里的地址都不符合公网单播格式，接不进来"
            elif private_n > 0:
                failure_state = "private_only"
                failure = f"清单里只有内网地址（{private_n} 条），公网侧连不上"
            else:
                failure_state = "placeholder"
                failure = "清单里只有频道名、没有地址，等于没有"
            log(f"[自动源] {province}/{isp}：{failure}")
    else:
        failure_state = state
        failure = "公开库没有这份清单（社区没整理过）" if state == "missing" else "公开库取不到清单（网络问题）"
        log(f"[自动源] {province}/{isp} 清单取不到（{state}），本轮跳过，其它源不受影响")

    # 上游临时不可用 / 清单为空时，旧缓存比「什么都没有」强
    try:
        if path.exists() and path.stat().st_size > 0:
            log("[自动源] 沿用上次缓存的清单")
            old_rows = _rows_of_cache(path)
            _write_meta(
                settings, province, isp, "stale", failure + "，沿用上次缓存",
                len(old_rows), channel_names_of(settings, old_rows),
            )
            return path
    except OSError:
        pass
    _write_meta(settings, province, isp, failure_state, failure)
    return None


def auto_source(settings, log=None) -> dict | None:
    """给 ``load_sources()`` 用的源配置项。纯本地判断，不发任何网络请求。"""
    if not settings.auto_region:
        return None
    province, isp = region_of(settings)
    if _skip_reason(province, isp) or default_off(settings, province, isp):
        return None
    path = cache_path(settings, province, isp)
    try:
        if not path.exists() or path.stat().st_size == 0:
            return None
    except OSError:
        return None
    # trust = true：本省 CDN 按出口 IP 记并发，必须走串行慢探，
    # 不能跟着两百多条聚合源一起并发冲（会打成 302 无限循环）。
    return {
        "name": AUTO_SOURCE_NAME,
        "type": "local",
        "path": str(path),          # 绝对路径，load_sources 的相对路径补齐会跳过它
        "trust": True,
        "enabled": True,
    }


__all__ = [
    "AUTO_SOURCE_NAME", "DEFAULT_OFF_REGION", "MAX_ENTRIES", "clean_list",
    "region_of", "cache_path", "refresh", "auto_source", "status",
    "channel_names_of", "default_off", "explicitly_on",
]
