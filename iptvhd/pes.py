"""「聚合源-优选IP」采集器：从 iptvs.pes.im 的扫描 host 池里挑出本机可用的几台。

来源与性质（2026-12 实测，NAS 家宽）：
  iptvs.pes.im 是一个第三方闭源服务，返回全国各地被扫描到的 IPTV 网关
  （host:port + matchType + org）。这批 host 属「扫描源」，不是公开授权源，
  生命周期短、可用率约一成，所以本采集器**默认关闭**，由用户在面板开启。

流程：
  1. 拉源服务的 results 列表（4 类：txiptv / zhgxtv / jsmpeg / hsmdtv）；
  2. 每类按 org 轮转抽 scan_per_type 个 host，并发粗筛：抓频道表 → 测代表台
     （m3u8 + 首个分片），拿速率和分辨率；
  3. 每类按速率取前 top_n 个能出流的 host；
  4. 用这些 host 的完整频道表生成 Stream，交给现有管线统一匹配、探测、
     过滤、去重、排序——与其它聚合源合并，每台只留最优的一条。

请求量：粗筛约 4 类 × scan_per_type 个 host，并发 conc、单 host 超时 timeout，
默认约 1~2 分钟；全部只发 GET。
"""

from __future__ import annotations

import json
import re
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urljoin, urlsplit

from .collectors import Collector
from .models import Stream

SRC_URL = "https://iptvs.pes.im"
MATCH_TYPES = ("txiptv", "zhgxtv", "jsmpeg", "hsmdtv")

# hsmdtv 没有频道接口，频道表是固定的（来自同源脚本的 hsmd_address_list.txt）
HSMD_TABLE = [
    ("CCTV1", "/newlive/live/hls/1/live.m3u8"),
    ("CCTV2", "/newlive/live/hls/2/live.m3u8"),
    ("CCTV3", "/newlive/live/hls/3/live.m3u8"),
    ("CCTV4", "/newlive/live/hls/4/live.m3u8"),
    ("CCTV5", "/newlive/live/hls/5/live.m3u8"),
    ("CCTV5+", "/newlive/live/hls/6/live.m3u8"),
    ("CCTV6", "/newlive/live/hls/7/live.m3u8"),
    ("CCTV7", "/newlive/live/hls/8/live.m3u8"),
    ("CCTV8", "/newlive/live/hls/9/live.m3u8"),
    ("CCTV9", "/newlive/live/hls/10/live.m3u8"),
    ("CCTV10", "/newlive/live/hls/11/live.m3u8"),
    ("CCTV11", "/newlive/live/hls/12/live.m3u8"),
    ("CCTV12", "/newlive/live/hls/13/live.m3u8"),
    ("CCTV13", "/newlive/live/hls/14/live.m3u8"),
    ("CCTV14", "/newlive/live/hls/15/live.m3u8"),
    ("CCTV15", "/newlive/live/hls/16/live.m3u8"),
    ("CCTV16", "/newlive/live/hls/17/live.m3u8"),
    ("CGTN", "/newlive/live/hls/18/live.m3u8"),
    ("福建综合", "/newlive/live/hls/19/live.m3u8"),
    ("东南卫视", "/newlive/live/hls/20/live.m3u8"),
    ("福建乡村振兴", "/newlive/live/hls/21/live.m3u8"),
    ("福建新闻", "/newlive/live/hls/22/live.m3u8"),
    ("福建电视剧", "/newlive/live/hls/23/live.m3u8"),
    ("福建旅游", "/newlive/live/hls/24/live.m3u8"),
    ("福建经济生活", "/newlive/live/hls/25/live.m3u8"),
    ("福建少儿", "/newlive/live/hls/26/live.m3u8"),
    ("海峡卫视", "/newlive/live/hls/27/live.m3u8"),
    ("厦门卫视", "/newlive/live/hls/28/live.m3u8"),
    ("东方卫视", "/newlive/live/hls/29/live.m3u8"),
    ("湖南卫视", "/newlive/live/hls/30/live.m3u8"),
    ("江苏卫视", "/newlive/live/hls/31/live.m3u8"),
    ("浙江卫视", "/newlive/live/hls/32/live.m3u8"),
    ("河北卫视", "/newlive/live/hls/33/live.m3u8"),
    ("广东卫视", "/newlive/live/hls/34/live.m3u8"),
    ("山东卫视", "/newlive/live/hls/35/live.m3u8"),
    ("湖北卫视", "/newlive/live/hls/36/live.m3u8"),
    ("深圳卫视", "/newlive/live/hls/37/live.m3u8"),
    ("黑龙江卫视", "/newlive/live/hls/38/live.m3u8"),
    ("贵州卫视", "/newlive/live/hls/39/live.m3u8"),
    ("安徽卫视", "/newlive/live/hls/40/live.m3u8"),
]

DEFAULT_TOP_N = 3
DEFAULT_SCAN_PER_TYPE = 24
DEFAULT_TIMEOUT = 6.0
DEFAULT_CONC = 8
DEFAULT_MIN_SPEED = 0.0  # MB/s，0 = 只要能出流


def _base(host: str) -> str:
    host = (host or "").strip().rstrip("/")
    return host if host.startswith(("http://", "https://")) else "http://" + host


def _get(http, url: str, timeout: float, limit: int = 512 * 1024):
    """GET 一次，返回 (status, body, final_url, err)。

    用绝对截止时间限制整次请求（连接 + 首字节 + 读体），慢滴流也不会拖过 timeout。
    """
    deadline = time.monotonic() + max(0.5, float(timeout))
    try:
        resp = http.get(url, limit=limit, deadline=deadline)
    except Exception as exc:  # noqa: BLE001
        return 0, b"", url, f"{type(exc).__name__}: {exc}"
    body = resp.body or b""
    if resp.status == 200 and body:
        return 200, body, resp.url or url, ""
    return resp.status, body, resp.url or url, resp.error or f"HTTP {resp.status}"


# --------------------------------------------------------------------------- #
# 各类型抓频道表
# --------------------------------------------------------------------------- #
def fetch_channels(http, item: dict, timeout: float):
    """返回 (channels, err)：channels 为 [(name, url)]。"""
    host = str(item.get("host") or "")
    mt = str(item.get("matchType") or "")
    base = _base(host)
    if not host:
        return [], "no host"

    if mt == "txiptv":
        status, body, _, err = _get(http, f"{base}/iptv/live/1000.json?key=txiptv", timeout)
        if status != 200:
            return [], f"频道JSON {status or err}"
        try:
            data = json.loads(body.decode("utf-8", errors="ignore")).get("data") or []
        except Exception as exc:  # noqa: BLE001
            return [], f"JSON 解析失败: {exc}"
        out = []
        for it in data:
            if not isinstance(it, dict):
                continue
            name = str(it.get("name") or "").strip()
            u = str(it.get("url") or "").strip()
            if not name or not u or "," in u:
                continue
            if "http" in u:
                full = u
            elif u.startswith("/"):
                full = base + u
            else:
                full = base + "/" + u
            out.append((name, full))
        return out, ""

    if mt == "zhgxtv":
        status, body, _, err = _get(http, f"{base}/ZHGXTV/Public/json/live_interface.txt", timeout)
        if status != 200:
            return [], f"接口 {status or err}"
        out = []
        for line in body.decode("utf-8", errors="ignore").splitlines():
            line = line.strip()
            if "," not in line:
                continue
            parts = line.split(",")
            if len(parts) < 2:
                continue
            name = parts[0].strip()
            up = parts[1].strip()
            if not name or not up:
                continue
            if up.startswith("http"):
                p = urlsplit(up)
                full = f"{p.scheme}://{host}{p.path}" + (f"?{p.query}" if p.query else "")
            elif up.startswith("/"):
                full = base + up
            else:
                full = base + "/" + up
            out.append((name, full))
        return out, ""

    if mt == "jsmpeg":
        status, body, _, err = _get(http, f"{base}/streamer/list", timeout)
        if status != 200:
            return [], f"streamer/list {status or err}"
        try:
            data = json.loads(body.decode("utf-8", errors="ignore"))
        except Exception as exc:  # noqa: BLE001
            return [], f"JSON 解析失败: {exc}"
        out = []
        for it in data if isinstance(data, list) else []:
            if not isinstance(it, dict):
                continue
            name = str(it.get("name") or "").strip()
            key = str(it.get("key") or "").strip()
            if not name or not key:
                continue
            out.append((name, f"{base}/hls/{key}/index.m3u8"))
        return out, ""

    if mt == "hsmdtv":
        return [(n, base + p) for n, p in HSMD_TABLE], ""

    return [], f"未知类型 {mt}"


# --------------------------------------------------------------------------- #
# 测速 / 抽分辨率
# --------------------------------------------------------------------------- #
def _first_uri(text: str, base: str) -> str:
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            return urljoin(base, line)
    return ""


def measure(http, url: str, timeout: float,
            max_bytes: int = 4 * 1024 * 1024, max_secs: float = 4.0) -> dict:
    """拉 m3u8 → 首个分片，返回测速/分辨率信息（speed 单位 MB/s）。"""
    res = {"ok": False, "speed": 0.0, "width": 0, "height": 0, "codec": "",
           "bytes": 0, "err": ""}
    status, body, final, err = _get(http, url, timeout, limit=256 * 1024)
    if status != 200 or not body:
        res["err"] = f"m3u8 {status or err}"
        return res
    text = body.decode("utf-8", errors="ignore")
    if "#EXTM3U" not in text.upper():
        res["err"] = "不是 m3u8"
        return res
    base = final or url
    if "#EXT-X-STREAM-INF" in text.upper():
        sub = _first_uri(text, base)
        if not sub:
            res["err"] = "master 无子清单"
            return res
        status, body, final, err = _get(http, sub, timeout, limit=256 * 1024)
        if status != 200 or not body:
            res["err"] = f"子清单 {status or err}"
            return res
        text = body.decode("utf-8", errors="ignore")
        base = final or sub
    seg = _first_uri(text, base)
    if not seg:
        res["err"] = "清单无分片"
        return res

    deadline = time.monotonic() + max(0.5, float(max_secs))
    try:
        resp = http.get(seg, limit=max_bytes, deadline=deadline)
    except Exception as exc:  # noqa: BLE001
        res["err"] = f"分片 {type(exc).__name__}: {exc}"
        return res
    data = resp.body or b""
    if not data:
        res["err"] = f"分片空 {resp.error or resp.status}"
        return res
    res["bytes"] = len(data)
    # speed_mbps 是比特/秒，这里统一换算成 MB/s 便于和面板/日志里的测速口径对上
    res["speed"] = round(float(resp.speed_mbps or 0.0) / 8.0, 3)
    is_ts = data[:1] == b"\x47"
    try:
        from .videoinfo import probe as probe_resolution

        r = probe_resolution(data[: 1536 * 1024])
        res["width"], res["height"], res["codec"] = r.width, r.height, r.codec
    except Exception:  # noqa: BLE001
        pass
    res["ok"] = bool(is_ts or res["width"] > 0 or len(data) > 100_000)
    if not res["ok"]:
        res["err"] = f"分片非TS/太小 ({len(data)}B)"
    return res


def pick_channel(channels: list[tuple[str, str]]) -> tuple[str, str]:
    """优先挑一个代表台来测速，便于横向比较画质。"""
    prefer = [
        r"cctv[\s\-_]*1(?!\d)", r"cctv1(?!\d)", r"中央.*1", r"cctv[\s\-_]*5(?!\d)",
        r"湖南卫视", r"浙江卫视", r"江苏卫视", r"东方卫视", r"北京卫视", r"广东卫视",
    ]
    for pat in prefer:
        rx = re.compile(pat, re.I)
        for name, url in channels:
            if rx.search(name):
                return name, url
    return channels[0]


# --------------------------------------------------------------------------- #
# 单 host 粗筛
# --------------------------------------------------------------------------- #
def probe_host(http, item: dict, timeout: float) -> dict:
    host = str(item.get("host") or "")
    mt = str(item.get("matchType") or "")
    org = str(item.get("org") or "")
    rec = {"type": mt, "host": host, "org": org, "table_ok": False, "n_channels": 0,
           "channels": [], "sample": "", "speed": 0.0, "width": 0, "height": 0,
           "codec": "", "ok": False, "err": ""}
    channels, err = fetch_channels(http, item, timeout)
    if not channels:
        rec["err"] = err or "无频道"
        return rec
    rec["table_ok"] = True
    rec["n_channels"] = len(channels)
    rec["channels"] = channels
    name, url = pick_channel(channels)
    rec["sample"] = name
    m = measure(http, url, timeout)
    rec.update({
        "ok": m["ok"], "speed": m["speed"], "width": m["width"], "height": m["height"],
        "codec": m["codec"], "err": m["err"],
    })
    return rec


def sample_hosts(results: list[dict], per_type: int, seed: int) -> list[dict]:
    """每类型按 org 轮转抽样，尽量覆盖不同运营商/地区（与探针同一算法）。"""
    import random

    rng = random.Random(seed)
    by_type: dict[str, list[dict]] = defaultdict(list)
    for it in results:
        if not isinstance(it, dict):
            continue
        by_type[str(it.get("matchType") or "")].append(it)
    picked: list[dict] = []
    for mt in sorted(by_type):
        if mt not in MATCH_TYPES:
            continue
        items = list(by_type[mt])
        rng.shuffle(items)
        by_org: dict[str, list[dict]] = defaultdict(list)
        for it in items:
            by_org[str(it.get("org") or "?")].append(it)
        orgs = list(by_org)
        rng.shuffle(orgs)
        take: list[dict] = []
        while len(take) < per_type and any(by_org[o] for o in orgs):
            for o in orgs:
                if by_org[o] and len(take) < per_type:
                    take.append(by_org[o].pop())
        picked.extend(take)
    return picked


def select_top(records: list[dict], top_n: int, min_speed: float = 0.0) -> list[dict]:
    """每类取速率前 top_n 个能出流的 host（速度相同看分辨率）。"""
    by_type: dict[str, list[dict]] = defaultdict(list)
    for r in records:
        if r.get("ok") and float(r.get("speed") or 0.0) >= min_speed:
            by_type[str(r.get("type") or "")].append(r)
    picked: list[dict] = []
    for mt in sorted(by_type):
        rows = sorted(
            by_type[mt],
            key=lambda x: (-float(x.get("speed") or 0.0), -int(x.get("height") or 0)),
        )
        picked.extend(rows[: max(1, int(top_n))])
    return picked


def _screen_client(client, timeout: float):
    """粗筛专用客户端：短超时、不重试，避免一个死 host 占住并发位太久。

    单独抽成函数是为了测试能替换成假客户端，不真的发网络请求。
    """
    from .net import HttpClient

    return HttpClient(
        user_agent=getattr(client, "user_agent", "") or "",
        timeout=timeout,
        retries=1,
        proxy=getattr(client, "proxy", "") or "",
    )


class PesCollector(Collector):
    """iptvs.pes.im 扫描源池：粗筛 host → 取每类前 N 台 → 交管线统一处理。"""

    kind = "pes"

    def collect(self, client) -> list[Stream]:
        cfg = self.config
        url = str(cfg.get("url") or SRC_URL).strip()
        top_n = max(1, int(cfg.get("top_n") or DEFAULT_TOP_N))
        scan_per_type = max(top_n, int(cfg.get("scan_per_type") or DEFAULT_SCAN_PER_TYPE))
        timeout = float(cfg.get("timeout") or DEFAULT_TIMEOUT)
        conc = max(1, int(cfg.get("conc") or DEFAULT_CONC))
        min_speed = float(cfg.get("min_speed") or DEFAULT_MIN_SPEED)
        self.notes = []

        resp = client.get(url, limit=8 * 1024 * 1024)
        if resp.status != 200 or not resp.body:
            raise RuntimeError(f"pes.im 源服务不可用：{resp.error or resp.status}")
        try:
            data = json.loads(resp.body.decode("utf-8", errors="ignore"))
            results = data.get("results") or []
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"pes.im 返回内容解析失败：{exc}") from exc
        results = [x for x in results if isinstance(x, dict) and x.get("host")]
        if not results:
            raise RuntimeError("pes.im 返回空列表（接口字段可能已变）")

        # 粗筛专用客户端：短超时、不重试，避免一个死 host 占住并发位太久
        http = _screen_client(client, timeout)
        picked = sample_hosts(results, scan_per_type, seed=int(time.strftime("%Y%m%d")))
        records: list[dict] = []
        with ThreadPoolExecutor(max_workers=conc) as pool:
            futs = {pool.submit(probe_host, http, it, timeout): it for it in picked}
            for fut in as_completed(futs):
                it = futs[fut]
                try:
                    records.append(fut.result())
                except Exception as exc:  # noqa: BLE001
                    records.append({
                        "type": str(it.get("matchType") or ""),
                        "host": str(it.get("host") or ""), "org": str(it.get("org") or ""),
                        "table_ok": False, "n_channels": 0, "channels": [], "ok": False,
                        "speed": 0.0, "height": 0, "err": f"探针异常 {exc}",
                    })

        chosen = select_top(records, top_n, min_speed)
        if not chosen:
            raise RuntimeError(
                f"pes.im 抽了 {len(picked)} 个 host 均未能出流（每类 ≤{scan_per_type} 个，"
                f"超时 {timeout:g}s）"
            )

        streams: list[Stream] = []
        seen: set[str] = set()
        for rec in chosen:
            for name, link in rec.get("channels") or []:
                link = str(link or "").strip()
                if not link or link in seen:
                    continue
                seen.add(link)
                streams.append(Stream(url=link, raw_name=str(name or "").strip()))
        return self._tag(streams)
