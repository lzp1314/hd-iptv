"""公网直链台标：专给「飞牛影视 + 局域网订阅」这一种场景用。

## 为什么需要它

飞牛影视的台标是**它自己的服务端**去拉的，不是浏览器。它拉图时会拒掉私网
地址（SSRF 防护），所以用 ``http://192.168.x.x:9797/logo/CCTV-1.png`` 加
订阅，列表里一片灰块——地址没错、图也没错，是它不接这类地址。

换成公网 https 域名（反向代理）就好了，但不是每个用户都有域名。所以这里
另开一条路：把 ``tvg-logo`` 直接写成公网图床的直链，谁也不经过用户自己的
网络，NAS 只要能上网就行。

## 为什么要「先验证再写」

图床对 UA 的敏感程度实测差异极大：

    logo.catvod.com     浏览器 UA 200 / Go 默认 UA 403 / curl 403
    jsd.onmicrosoft.cn  任何 UA 都 200

飞牛用哪个 UA 拉图我们不知道，所以**只能用对 UA 不敏感的那一家**（jsdelivr
家族），并且必须逐个台验证过「这张图真的存在」才写进 m3u——它的命名规则
和频道名并不一一对应（``CCTV-6`` 要用 ``CCTV6.png``），写错就是 404。

没验证通过的台一律回退本机 ``/logo/``，宁可灰着，也不写一条打不开的地址。

## 覆盖率（真实 173 个频道实测）

    央视 CCTV 全系列  100%（17/17）
    卫视              97%（36/37）
    地方/其它         19%（22/113）

补齐命名错位后（``CCTV风云剧场 -> 风云剧场.png``、``国学频道 -> 国学.png``、
``CGTN 西班牙语 -> CGTN西语.png``），一份真实的 99 台订阅（央视 61 + 运营商
93，去重后 99）命中率从 69/99 升到 **83/99（84%）**。剩下 16 个全是图床确实
没有的：地级市台（洛阳、苏州各 5 个）、湖北除卫视外的省市频道、德化、梨园。

所以这个开关只为飞牛影视开，别的播放器用本机代理更稳（图全、不依赖公网）。
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

# 只认「直接吐出图片」的地址，301/302 一律当这家不给图。
#
# 2026-12 实测：jsdelivr 的几个国内镜像（jsd.onmicrosoft.cn / cdn. / fastly.）
# 已经不再直接送文件，而是 301 跳到 raw.githubusercontent.com —— 那台在国内
# 基本连不上。旧版本会跟着跳转，于是「验证通过」，写进 m3u 的却是会跳走的
# 地址，飞牛拿到 301 就放弃，列表一片灰块。所以这里禁掉自动跳转，并且只认
# 200 + image/png。
#
# 实测现状：gcore 直给；raw.githubusercontent.com 直给但国内不稳；另两个 301。
MIRRORS = (
    "https://gcore.jsdelivr.net/gh/fanmingming/live@main/tv/{name}.png",
    "https://raw.githubusercontent.com/fanmingming/live/main/tv/{name}.png",
    "https://jsd.onmicrosoft.cn/gh/fanmingming/live@main/tv/{name}.png",
    "https://fastly.jsdelivr.net/gh/fanmingming/live@main/tv/{name}.png",
)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """3xx 直接抛 HTTPError，不跟去别的域名。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)

# 命中结果留 7 天；没图的留 1 天就重试（图床偶尔补图）。
TTL_HIT = 7 * 86400
TTL_MISS = 86400

# 缓存格式版本。换镜像、改判定规则时必须加一：老缓存里的地址可能已经不能
# 直连（301 跳去外网），留着会让用户「验证过但全是灰块」，而且一留就是七天。
CACHE_VERSION = 2

# 4 并发是实测出来的上限：12 并发会被图床当爬虫，返回假 404。
WORKERS = 4


def variants(name: str) -> list[str]:
    """同一个台在图床上的几种可能写法。原名优先，其余是实测补的错位。"""
    raw = (name or "").strip()
    if not raw:
        return []
    out = [
        raw,                                    # 原名
        raw.rstrip("_"),                        # 运营商的尾下划线
        raw.replace("_", ""),
        raw.replace("-", "").replace(" ", ""),  # CCTV-6 -> CCTV6（主力写法）
        raw.replace("-", ""),
        raw.replace(" ", ""),
    ]
    # 央视频的付费频道带「CCTV」前缀，图床上反而没有：
    # CCTV风云剧场 -> 风云剧场.png、CCTV兵器科技 -> 兵器科技.png
    # 但 CCTV-1 去掉前缀只剩「1」，纯数字没有意义，所以只在后面是文字时才试。
    stripped = re.sub(r"^cctv[-\s_]*", "", raw, flags=re.I)
    if stripped != raw and re.search(r"[^\d\s\-_]", stripped):
        out.append(stripped)
        out.append(stripped.replace(" ", ""))
    # 图床上有些台不带「频道」二字：国学频道 -> 国学.png
    if raw.endswith("频道") and len(raw) > 2:
        out.append(raw[:-2])
    aliases = {
        "中国教育1": ["CETV1"],
        "中国教育2": ["CETV2"],
        "中国教育4": ["CETV4"],
        # CGTN 小语种在图床上是简称写法
        "CGTN西班牙语": ["CGTN西语"],
        "CGTN阿拉伯语": ["CGTN阿语"],
        # 北京卡酷少儿在图床上叫「卡酷少儿」
        "北京卡酷少儿": ["卡酷少儿"],
    }
    out.extend(aliases.get(raw.replace(" ", ""), []))
    seen: list[str] = []
    for item in out:
        if item and item not in seen:
            seen.append(item)
    return seen


def probe(name: str, timeout: float = 6.0) -> str:
    """按变体顺序试，返回第一条真有图的公网地址；都没有就返回空串。

    **三家镜像是同一个仓库的 CDN**（fanmingming/live），内容完全一致，
    所以它们是「某家 CDN 挂了时的备份」，不是内容互补。据此做两条优化：

    1. 某台在这一家返回的全是 404，说明「这个文件确实不存在」，换镜像
       也是同一个仓库，必然还是 404 —— 直接判空，不再白打两轮。
    2. 只有遇到网络级失败（超时、连不上）才换下一家。

    实测：不这么做的版本每个没图的台要打 18 次请求，173 个台预热 170 秒；
    改成这样后最多 6 次，全量 60 秒以内，命中结果一个不少。
    """
    labels = variants(name)
    if not labels:
        return ""
    for template in MIRRORS:
        all_404 = True
        for label in labels:
            url = template.format(name=urllib.parse.quote(label, safe=""))
            # 故意不带 UA：飞牛的 UA 未知，能在「裸请求」下取到才算数
            request = urllib.request.Request(url)
            try:
                with _OPENER.open(request, timeout=timeout) as resp:
                    ctype = resp.headers.get("Content-Type", "")
                    body = resp.read(32)
                    # 必须既是 PNG 又确实是图片类型：有的镜像会回一张 html 的
                    # 「正在跳转」页，光看字节前缀不够。
                    if body.startswith(PNG_MAGIC) and ctype.startswith("image"):
                        return url
            except urllib.error.HTTPError as exc:
                if exc.code != 404:
                    all_404 = False        # 3xx/403/429，换镜像可能有用
            except (urllib.error.URLError, TimeoutError, OSError, ValueError):
                all_404 = False            # 网络级失败，换镜像可能有用
        if all_404:
            return ""                      # 同仓库，换镜像也是 404
    return ""


class RemoteLogos:
    """频道名 → 已验证的公网直链。结果落盘，重启不用重跑。"""

    def __init__(self, cache_file: Path | str, *, workers: int = WORKERS):
        self.file = Path(cache_file)
        self.workers = max(1, workers)
        # name -> (url, at)。url 为空表示「验证过、没有图」。
        self._map: dict[str, tuple[str, float]] = {}
        self._pending: set[str] = set()
        self._queue: list[str] = []
        self._lock = threading.Lock()
        self._busy = False
        self._thread: threading.Thread | None = None
        self._load()

    # ---------- 缓存 ----------

    def _load(self) -> None:
        try:
            raw = json.loads(self.file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        # 旧格式/旧版本一律不认：里面的地址可能已经指向会跳走的镜像
        if raw.get("v") != CACHE_VERSION:
            return
        items = raw.get("map")
        if not isinstance(items, dict):
            return
        for name, value in items.items():
            if isinstance(value, str):            # 旧格式，兼容一下
                self._map[name] = (value, time.time())
            elif isinstance(value, list) and len(value) == 2:
                try:
                    self._map[name] = (str(value[0] or ""), float(value[1] or 0))
                except (TypeError, ValueError):
                    continue

    def _save(self) -> None:
        with self._lock:
            payload = {"v": CACHE_VERSION,
                       "map": {k: [v[0], v[1]] for k, v in self._map.items()}}
        try:
            self.file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.file)
        except OSError:
            pass

    # ---------- 查询 ----------

    def cached(self, name: str) -> str:
        """只查缓存，不触发任何请求。没命中或已过期都返回空串。"""
        item = self._map.get(name)
        if not item:
            return ""
        url, at = item
        ttl = TTL_HIT if url else TTL_MISS
        if time.time() - at > ttl:
            return ""
        return url

    def url_for(self, name: str) -> str:
        """给渲染用的入口：缓存里有就给，没有就排进后台队列并返回空串。

        返回空串时调用方会回退本机 ``/logo/``——**绝不现查**，一条 m3u 里
        几十个台各等 8 秒超时是不可接受的。
        """
        url = self.cached(name)
        if url:
            return url
        self.warm([name])
        return ""

    # ---------- 预热 ----------

    def warm(self, names: list[str], *, force: bool = False) -> None:
        """把还没验证过的台排进后台。已在跑就只入队，由同一个消费者接着做。"""
        now = time.time()
        with self._lock:
            for name in names:
                name = (name or "").strip()
                if not name:
                    continue
                item = self._map.get(name)
                if item and not force:
                    ttl = TTL_HIT if item[0] else TTL_MISS
                    if now - item[1] <= ttl:
                        continue
                if name in self._pending:
                    continue
                self._pending.add(name)
                self._queue.append(name)
            if self._busy or not self._queue:
                return
            self._busy = True
        self._thread = threading.Thread(target=self._run, name="remote-logo", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        """常驻消费者：边做边看队列，中途 warm 进来的台会被继续处理。"""
        pool = ThreadPoolExecutor(max_workers=self.workers)
        try:
            while True:
                with self._lock:
                    if not self._queue:
                        self._busy = False
                        return
                    batch = self._queue[: self.workers * 4]
                    del self._queue[: len(batch)]
                for name, url in zip(batch, pool.map(self._probe_one, batch)):
                    with self._lock:
                        self._map[name] = (url, time.time())
                        self._pending.discard(name)
                self._save()
        finally:
            pool.shutdown(wait=False)
            with self._lock:
                self._busy = False

    @staticmethod
    def _probe_one(name: str) -> str:
        url = probe(name)
        time.sleep(0.05)          # 主动降速，别让图床当成爬虫
        return url

    # ---------- 状态 ----------

    def stats(self) -> dict:
        now = time.time()
        hit = miss = 0
        for url, at in self._map.values():
            if now - at > (TTL_HIT if url else TTL_MISS):
                continue
            if url:
                hit += 1
            else:
                miss += 1
        return {"ready": hit, "empty": miss, "busy": self._busy,
                "pending": len(self._pending)}


__all__ = ["RemoteLogos", "probe", "variants"]
