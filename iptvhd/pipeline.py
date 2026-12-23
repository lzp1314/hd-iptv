"""更新管线：采集 → 匹配 → 探测 → 过滤 → 输出。"""

from __future__ import annotations

import json
import math
import os
import time
import tomllib
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import autoregion, history, writers
from .collectors import Collector, SubscriptionCollector, build_collectors, parse_list
from .models import Channel, RunReport, Stream, need_mbps
from .net import build_client
from .normalize import ChannelMatcher, load_channels
from .probe import probe_gentle, probe_many
from .relay import needs_relay, plain_slug, static_slug
from .settings import (
    Settings,
    append_public_sources,
    display_module,
    prune_demo_sources,
    upgrade_channels,
    upgrade_sources,
)

Logger = Callable[[str], None]


def _noop(_: str) -> None:
    return None


# --------------------------------------------------------------------------- #
# 分模块台账与有序处理
#
# 全量更新时各模块的流曾经混在一锅里探测、共用一个预算，结果大源（聚合源
# 一千多条）占满预算，小源（优选 IP、自定义源）一条都没轮到，还统一记成
# 「探测超时」，看不出是慢还是没排上。现在每个展示模块有自己的台账和预算，
# 日志按模块分区，面板可以按模块看，互不挤压。
# --------------------------------------------------------------------------- #
# 处理顺序：官方源先串行慢探（不占并发池），其余按这个顺序逐个模块跑完。
_MODULE_ORDER = ("湖北移动源", "央视频", "咪咕视频", "第三方聚合源", "少儿频道")
# 每个模块探测预算的保底秒数（条数再少也给它这么多，保证小源能探完）
_MODULE_BUDGET_FLOOR = 60.0

# 探测失败原因归类（台账里按这个计数，避免一条条长报错堆在一起）
_PROBE_REASON_RULES = (
    ("预算截断", ("预算截断",)),
    ("探测超时", ("超时", "Timeout", "timed out", "长时间读不完")),
    ("广告/占位源", ("同一个地址被多个台共用",)),
    ("HTTP 403", ("403",)),
    ("HTTP 404", ("404",)),
    ("非 m3u8 清单", ("m3u8", "清单")),
)


def _order_modules(names: list[str]) -> list[str]:
    """把模块名排成固定顺序：内置优先，其余（自定义源等）保持出现顺序。"""
    seen: list[str] = []
    for n in names:
        if n and n not in seen:
            seen.append(n)
    head = [m for m in _MODULE_ORDER if m in seen]
    return head + [m for m in seen if m not in _MODULE_ORDER]


def _order_collectors(collectors: list[Collector]) -> list[Collector]:
    """同一模块的采集器排在一起，日志和预算都按模块成段，不交错。"""
    order = _order_modules([display_module(c.name) for c in collectors])
    rank = {m: i for i, m in enumerate(order)}
    return sorted(collectors, key=lambda c: rank.get(display_module(c.name), len(rank)))


def _new_ledger(name: str) -> dict:
    """一个展示模块的台账：从采集到产出频道，每一步都记数、记原因。"""
    return {
        "name": name,
        "collectors": [],
        "collected": 0,
        "deduped": 0,
        "duplicates": 0,
        "matched": 0,
        "probed": 0,
        "probe_ok": 0,
        "alive": 0,
        "dropped_probe": {},
        "dropped_filter": {},
        "channels": 0,
        "probe_budget": 0.0,
        "probe_elapsed": 0.0,
        "elapsed": 0.0,
        "errors": [],
        "notes": [],
    }


def _probe_reason(error: str) -> str:
    """把一条探测错误归成一类；台账、日志、面板都用同一套分类名。"""
    text = str(error or "").strip() or "未知"
    for label, hints in _PROBE_REASON_RULES:
        if any(h in text for h in hints):
            return label
    return text[:40]


def _module_probe_budgets(sizes: dict[str, int], settings: Settings) -> dict[str, float]:
    """按模块分配探测预算（秒）。

    需求估算 = 保底 60s 与「条数 / 并发 × 单条上限」取大；总需求不超过全局
    ``probe_budget`` 时各拿各的，超了就按需求比例分、并给每个模块保底一份，
    这样小源不会被大源挤到 0，被截断的只会是超出自己份额的大源。
    """
    if not sizes:
        return {}
    total_budget = max(0.0, float(settings.probe_budget))
    conc = max(1, int(settings.concurrency))
    timeout = max(0.0, float(settings.probe_timeout))
    try:
        floor = float(settings.get("probe", "module_floor", _MODULE_BUDGET_FLOOR))
    except (TypeError, ValueError):
        floor = _MODULE_BUDGET_FLOOR
    floor = max(0.0, floor)
    need = {
        m: max(floor, math.ceil(max(0, n) / conc) * timeout)
        for m, n in sizes.items()
    }
    total_need = sum(need.values())
    if total_budget <= 0:
        # 0 = 不设预算（由单条上限兜底）；给一个和需求一样的数，不当作截断
        return need
    if total_need <= total_budget:
        return need
    min_floor = min(floor, total_budget / max(1, len(sizes)))
    alloc = {
        m: max(min_floor, total_budget * need[m] / total_need) for m in sizes
    }
    over = sum(alloc.values()) - total_budget
    if over > 0:
        free = {m: alloc[m] - min_floor for m in sizes if alloc[m] > min_floor}
        free_total = sum(free.values())
        if free_total > 0:
            for m, v in free.items():
                alloc[m] -= min(over * v / free_total, v)
    return alloc


def load_sources(settings: Settings, log: Logger | None = None) -> list[dict]:
    sources: list[dict] = []
    path = settings.sources_file
    if path.exists():
        with path.open("rb") as fp:
            data = tomllib.load(fp)
        raw = data.get("source", [])
        if isinstance(raw, list):
            sources.extend(x for x in raw if isinstance(x, dict))

    # 环境变量里追加订阅源，便于 CI / Secret 注入
    extra = os.environ.get("HDIPTV_SUBSCRIBE", "").strip()
    if extra:
        for line in extra.replace(",", "\n").splitlines():
            url = line.strip()
            if url:
                sources.append({"name": f"env-{len(sources)}", "type": "subscription", "url": url})

    # 按省份自动挂一份本省运营商单播清单。这里只判断「本地缓存文件在不在」，
    # 不发网络请求；清单由 run_update() 开头的 refresh() 落盘。放在 skip 之前，
    # 这样 HDIPTV_SKIP_SOURCES=本省自动源 也能把它关掉。
    auto = autoregion.auto_source(settings)
    if auto:
        sources.append(auto)

    # 按名字整条跳过。给的是「不在本省宽带上」的人用：运营商官方源是按省隔离的，
    # 外省的出口 IP 一律 403/302 循环，开着只会白跑一趟并在面板上留一片灰。
    # 写名字而不是类型，是因为同名源可能换 type，但「运营商官方源」这个名字稳定。
    skip = {
        x.strip().lower()
        for x in os.environ.get("HDIPTV_SKIP_SOURCES", "").replace("，", ",").split(",")
        if x.strip()
    }
    if skip:
        kept = [x for x in sources if str(x.get("name", "")).strip().lower() not in skip]
        dropped = len(sources) - len(kept)
        if dropped and log:
            log(f"[源] 按 HDIPTV_SKIP_SOURCES 跳过 {dropped} 个源")
        sources = kept

    # 咪咕：按配置段注入，不写死在 sources.toml。这样面板上开关、改画质、
    # 改刷新间隔都立刻生效，宿主机上挂着的旧 sources.toml 也照样有这条源；
    # 账号和令牌只在播放时从 settings 读，不经过这里、不落盘到源配置。
    # 只有配置文件里显式带 [migu] 段（新模板自带、旧配置由升级补上）才注入：
    # 自建的最小配置（例如测试工程）不含这一段，就不会凭空多出一路网络采集。
    if (
        settings.has_migu_section
        and settings.migu_enabled
        and not settings.module_disabled("咪咕视频")
        and not any(str(x.get("type", "")).lower() == "migu" for x in sources)
    ):
        sources.append(
            {
                "name": "咪咕视频",
                "type": "migu",
                "enabled": True,
                "rate": settings.migu_rate,
                "refresh_minutes": settings.migu_refresh_minutes,
                "data_dir": str(settings.data_dir),
            }
        )

    # 「聚合源-优选IP」：iptvs.pes.im 扫描源池，默认关闭，面板开启后才注入。
    # 和咪咕一样走配置注入而不是写进 sources.toml，老用户那份旧配置不用迁移；
    # 关掉时完全不注入，不会多出任何网络请求。参数在 config.toml 的 [pes] 段调。
    if (
        settings.pes_enabled
        and not settings.module_disabled("聚合源-优选IP")
        and not any(str(x.get("type", "")).lower() == "pes" for x in sources)
    ):
        sources.append({
            "name": "聚合源-优选IP",
            "type": "pes",
            "enabled": True,
            "url": str(settings.get("pes", "url", "") or ""),
            "top_n": settings.get("pes", "top_n", 3),
            "scan_per_type": settings.get("pes", "scan_per_type", 24),
            "timeout": settings.get("pes", "timeout", 6.0),
            "conc": settings.get("pes", "conc", 8),
            "min_speed": settings.get("pes", "min_speed", 0.0),
        })

    # 少儿频道：独立采集源，跟央视频 / 咪咕 / 聚合源的开关互不影响。
    # 镜像直接复用现有列表的配置（用户改过 mirrors 也跟得上）；三路采集里
    # CCTV-14 和咪咕少儿分类不需要镜像，所以这里为空也不影响少儿组出台。
    from .kids import KIDS_MODULE

    if settings.kids_enabled and settings.has_kids_section:
        mirror_groups: list[list[str]] = []
        for item in sources:
            if str(item.get("name") or "").strip() not in ("官方直连", "聚合源-多线路"):
                continue
            urls = item.get("urls") or []
            if isinstance(urls, list) and urls:
                mirrors = [str(u).strip() for u in urls if str(u).strip()]
                if mirrors:
                    mirror_groups.append(mirrors)
        sources.append({
            "name": KIDS_MODULE,
            "type": "kids",
            "enabled": True,
            "url_groups": mirror_groups,
            "data_dir": str(settings.data_dir),
            "refresh_minutes": settings.migu_refresh_minutes,
        })

    # 本地源的相对路径统一按项目根目录解析，避免受工作目录影响
    for item in sources:
        if str(item.get("type", "")).lower() == "local" and item.get("path"):
            p = Path(str(item["path"]))
            if not p.is_absolute():
                item["path"] = str(settings.root / p)

    # 用户自定义源（面板「自定义源」里填的）。单独存 config/custom_sources.json：
    # 重写 sources.toml 会把用户手写的注释和顺序全冲掉，那是他自己的文件，
    # 不该由程序改写。关掉的那几条照样注入（enabled=False），面板才能列出来重开。
    from . import custom as custom_store

    sources.extend(custom_store.as_source_dicts(custom_store.load(settings)))

    # 内置的「运营商官方源」是湖北移动专属清单，只对湖北移动宽带有效。
    # 识别出的省份/运营商明确不是湖北移动时自动跳过，免得每轮白探一遍 403；
    # 还没识别出来时先不动（湖北移动首轮也能正常采到）。
    province, isp = autoregion.region_of(settings)
    if province and isp and (province, isp) != ("hubei", "mobile"):
        from . import region as _region

        where = " · ".join(
            x for x in (_region.PROVINCES.get(province, province), _region.ISP_NAMES.get(isp, isp)) if x
        )
        for item in sources:
            if str(item.get("name") or "").strip() != "运营商官方源":
                continue
            if item.get("enabled", True) and log:
                log(f"[源] 湖北移动源仅湖北移动可用，当前宽带为 {where}，本轮自动跳过")
            item["enabled"] = False

    # 面板关掉的模块就地标成 disabled：build_collectors 会跳过它，不采集；
    # 列表仍保留这条（只是 enabled=False），面板才能列出并让用户重新打开。
    for item in sources:
        name = str(item.get("name") or "").strip()
        if name and settings.module_disabled(name):
            item["enabled"] = False
    return sources


# --------------------------------------------------------------------------- #
# 定时抽测：默认零请求防限流，只在面板选定的整点做一次真实测速（码率/速率），
# 把结果缓存起来让面板能持续显示「码率/测速」而不是永远「未测速」。
# 以前是「每 N 轮抽一次」，轮到白天更新时会把央视频 61 台打到 403 冷却，
# 现在改由调度器在选定整点带 ``measure=True`` 触发（只更新央视频）。
# --------------------------------------------------------------------------- #
_MEASURE_FILE = "measure.json"          # 抽测结果缓存，落在 output 目录下


def _measure_path(settings: Settings) -> Path:
    return settings.data_dir / _MEASURE_FILE


def _load_measure(settings: Settings) -> dict:
    try:
        data = json.loads(_measure_path(settings).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_measure(settings: Settings, data: dict) -> None:
    try:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        _measure_path(settings).write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    except OSError:
        pass


def _enable_measure(sources: list[dict]) -> list[dict]:
    """抽测轮：给主源临时打开 resolve + verify_segment，采集阶段会去取地址并读分片测速。

    只改内存里的副本，不落盘——下一轮自动回到零请求模式，不会让限流常态化。
    """
    out: list[dict] = []
    for item in sources:
        item = dict(item)
        if str(item.get("type", "")).lower() == "yangshipin":
            item["resolve"] = True
            item["verify_segment"] = True
        out.append(item)
    return out


def _apply_measure_cache(streams: list, settings: Settings) -> None:
    """非抽测轮：把上一轮缓存下来的测速值按 slug 回填到 Stream 上。

    回填的是「上一次真实测速」的结果，可能已经过了一段时间，所以标个 note
    说明是历史抽测值；面板照常显示码率/测速，不用永远「未测速」。
    """
    cache = _load_measure(settings)
    if not cache:
        return
    for s in streams:
        if not s.slug:
            continue
        row = cache.get(s.slug)
        if not row:
            continue
        if s.bandwidth <= 0:
            s.bandwidth = int(row.get("bandwidth") or 0)
        if s.speed_mbps <= 0:
            s.speed_mbps = float(row.get("speed_mbps") or 0.0)
        if s.delay_ms <= 0:
            s.delay_ms = int(row.get("delay_ms") or 0)
        if (s.bandwidth or s.speed_mbps) and not s.note:
            s.note = "历史抽测"


def _extract_measure(streams: list, settings: Settings) -> None:
    """抽测轮：把这一轮真实测到的码率/速率按 slug 存进缓存，供后续轮次回填。"""
    cache = _load_measure(settings)
    for s in streams:
        if not s.slug:
            continue
        if not (s.bandwidth or s.speed_mbps):
            continue
        cache[s.slug] = {
            "bandwidth": s.bandwidth,
            "speed_mbps": s.speed_mbps,
            "delay_ms": s.delay_ms,
            "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
    _save_measure(settings, cache)


def _official_log_line(
    stream: Stream, elapsed: float | None, done: int, total: int, module: str = "湖北移动源",
) -> str:
    """官方源串行探测的逐条日志。

    咪咕/央视频这类「播放时才换票」的源，采集阶段只登记频道（playlist_only
    且 url 为空），探测时直接判通、不发请求也不下载。此时 speed=0、elapsed≈0
    是「压根没测」，不是「测出来 0」——照原样打成 0.0Mbps 会让人以为限流或
    故障。这里对它们改标「播放时测速」，和真正测过速率的本省源区分开。
    """
    name = stream.channel or stream.raw_name or "?"
    prefix = f"[探测·{module}] {done}/{total} {name}"
    if elapsed is None:
        result = "同台备用" if stream.ok else (stream.error or "跳过")
        return f"{prefix} — {result}"
    deferred = stream.playlist_only and not stream.url
    if stream.ok:
        if deferred:
            detail = f"{stream.height}P（播放时测速）" if stream.height else "播放时测速"
            return f"{prefix} 通 {detail}"
        detail = f"{stream.height}P {stream.speed_mbps:.1f}Mbps" if stream.height else ""
        return f"{prefix} {elapsed:.1f}s 通 {detail}".rstrip()
    return f"{prefix} {elapsed:.1f}s 弃 {stream.error or ''}".rstrip()


def _collect(settings: Settings, collectors: list[Collector], log: Logger) -> tuple[list[Stream], list[dict]]:
    client = build_client(
        user_agent=settings.user_agent,
        timeout=settings.timeout,
        retries=settings.retries,
        proxy=settings.proxy,
    )
    # 采集阶段共享一个 client：这里挂一份「模块→地址族三态」表，需要的采集器
    # （央视频/咪咕）自己读它建专用 client。
    client.module_ip_modes = dict(settings.module_ip_modes())
    streams: list[Stream] = []
    stats: list[dict] = []
    for collector in collectors:
        started = time.monotonic()
        module = display_module(collector.name)
        try:
            got = collector.collect(client)
            notes = [str(x) for x in (getattr(collector, "notes", []) or []) if str(x).strip()]
            streams.extend(got)
            stats.append(
                {
                    "name": collector.name,
                    "type": collector.kind,
                    "module": module,
                    "count": len(got),
                    "elapsed": round(time.monotonic() - started, 2),
                    "error": "",
                    "notes": notes,
                }
            )
            log(f"[采集·{module}] {collector.name}（{collector.kind}）→ {len(got)} 条")
            for note in notes:
                log(f"    [{module}] 跳过 {note}")
        except Exception as exc:  # noqa: BLE001 - 单个源失败不影响其它源
            notes = [str(x) for x in (getattr(collector, "notes", []) or []) if str(x).strip()]
            stats.append(
                {
                    "name": collector.name,
                    "type": collector.kind,
                    "module": module,
                    "count": 0,
                    "elapsed": round(time.monotonic() - started, 2),
                    "error": str(exc),
                    "notes": notes,
                }
            )
            log(f"[采集·{module}] {collector.name} 失败：{exc}")
            # 失败时的诊断信息（比如镜像挨个试都没通）比错误本身更有用
            for note in notes:
                log(f"    [{module}] {note}")
    return streams, stats


def _dedupe(streams: list[Stream]) -> list[Stream]:
    from .kids import KIDS_MODULE

    seen: set[str] = set()
    out: list[Stream] = []
    for s in streams:
        # 采集阶段可以只给 slug、不给地址（地址在播放时现换），这种条目按 slug 认
        key = s.url.strip() or (f"slug:{s.slug}" if s.slug else "")
        if not key:
            continue
        # 少儿模块故意和其它模块收同一批台，只是分组不同（家长在订阅里
        # 按分组挑）。全局按 URL/slug 去重会把少儿这一份整组吃掉，所以
        # 给它单独的命名空间：少儿内部照样去重，跨模块保留两条。
        if display_module(s.source) == KIDS_MODULE:
            key = f"kids:{key}"
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
    return out


def _migu_pid(slug: str) -> str:
    """咪咕现换票源的编号。不从 service 导入，避免模块回路。"""
    return slug[2:] if slug.startswith("m:") and slug[2:].isdigit() else ""


def _assign_all(
    streams: list[Stream], matcher: ChannelMatcher, log: Logger,
    matched_by: dict[str, int] | None = None,
) -> int:
    """给每条流填归一化频道名；模板里没有的台也保留原名。

    模块模式下 channels.txt 不再是「输出白名单」，只用来把各源对同一个台的
    不同叫法统一成一个名字（EPG、收藏、面板隐藏都靠它）。匹配不上的用原始
    名字，这样咪咕的 127 台、聚合源里的地方台不会被模板裁掉。
    ``matched_by`` 传入时按展示模块分别计数，供分模块台账使用。
    """
    matched = 0
    for s in streams:
        if not s.raw_name and s.group:
            s.raw_name = s.group
        result = matcher.match(s.raw_name)
        if result.channel is None and s.alt_name:
            result = matcher.match(s.alt_name)
        if result.channel is not None:
            s.channel = result.channel.name
            matched += 1
            if matched_by is not None:
                mod = display_module(s.source)
                matched_by[mod] = matched_by.get(mod, 0) + 1
        else:
            s.channel = (s.raw_name or "").strip()
        s.channel_group = result.channel.group if result.channel else (s.group or "未分组")
    log(f"[归一化] {matched}/{len(streams)} 条命中频道模板，其余保留原名")
    return matched


def _module_channels(
    streams: list[Stream], max_streams: int, log: Logger,
    template: list | None = None, agg_max_streams: int | None = None,
) -> list[Channel]:
    """按源条目拆成独立模块，模块内再按频道名聚合线路。

    ``Stream.source`` 是采集器写入的底层源名（如「官方直连」「综合频道」）。
    先归一到展示模块名再分 group：官方直连并入第三方聚合源与几条聚合线路并成
    一组、央视频的两个源并成一组、运营商官方源单独一组。面板开关和服务端订阅
    过滤都用同一个展示名，关一个开关整组一起消失，不会出现「显示合并了过滤却
    按老名字」。
    """
    from .settings import display_module

    grouped: dict[str, dict[str, list[Stream]]] = {}
    for s in streams:
        module = display_module((s.source or "").strip()) or "未分组"
        name = (s.channel or s.raw_name or s.group or "未命名").strip()
        grouped.setdefault(module, {}).setdefault(name, []).append(s)

    from .normalize import channel_display_key
    sort_key = channel_display_key(template)

    out: list[Channel] = []
    for module in sorted(grouped):
        # 聚合源每台多留几条备用线（慢线路排在后面），其它模块沿用全局上限
        limit = max_streams
        if agg_max_streams and module == "第三方聚合源":
            limit = max(max_streams, int(agg_max_streams))
        for name in sorted(grouped[module], key=sort_key):
            ch = Channel(name=name, group=module, streams=grouped[module][name])
            ch.accept(limit)
            out.append(ch)
    names = "、".join(sorted(grouped)[:8])
    log(f"[分组] {len(out)} 个频道分布在 {len(grouped)} 个源模块：{names}")
    return out


def _assign(streams: list[Stream], channels: list[Channel], matcher: ChannelMatcher, log: Logger) -> tuple[dict[str, list[Stream]], int]:
    by_channel: dict[str, list[Stream]] = {ch.name: [] for ch in channels}
    unmatched = 0
    for s in streams:
        if not s.raw_name and s.group:
            s.raw_name = s.group  # 少数列表把频道名写在分组里
        result = matcher.match(s.raw_name)
        # 显示名匹配不上时退回 tvg-name：有的列表显示名带长后缀，反而对不上
        if result.channel is None and s.alt_name:
            result = matcher.match(s.alt_name)
        if result.channel is None:
            unmatched += 1
            continue
        s.channel = result.channel.name
        s.channel_group = result.channel.group
        by_channel[result.channel.name].append(s)
    log(f"[匹配] 命中 {len(streams) - unmatched}/{len(streams)} 条，未匹配 {unmatched} 条")
    return by_channel, unmatched


def _filter_reason(s: Stream, settings: Settings) -> str:
    """这条流没进最终列表的原因；能通过返回空串。_filter 与分模块台账共用同一口径。"""
    if not s.ok:
        return "探测未通过"
    # 第三方聚合源用自己那套更宽松的门槛：外部公开清单里 720P 以下、不标分辨率、
    # 速率偏低是常态，套全局门槛会把大半频道整台筛没。排序仍按画质/速率排，
    # 慢线路只会排在后面当备用。
    agg = display_module(s.source or "") == "第三方聚合源"
    if agg:
        min_h = settings.agg_min_height
        min_speed = settings.agg_min_speed_mbps
        allow_unknown = settings.agg_allow_unknown
        ratio = settings.agg_speed_ratio
    else:
        min_h = settings.min_height
        min_speed = settings.min_speed_mbps
        allow_unknown = settings.allow_unknown
        ratio = settings.speed_ratio
    max_h = settings.max_height
    if _migu_pid(s.slug):
        # 官方现换票源：游客档只有 540P，套 720P 门槛会被整批筛掉。
        # 门槛是给第三方聚合源设的——一条稳的官方 540P 比标 720P 却
        # 一直等分片的聚合源流畅得多；排序里的官方加权会保证本省
        # 运营商源仍然排在它前面。
        return ""
    if s.custom:
        # 自定义源（rtp2http / 本地列表）没有多档画质可选，也报不出分辨率：
        # 裸流能下到字节就说明能用，套 720P 门槛会把整组台全筛掉。
        # 「不可用」在探测阶段已经挡过了（ok=False 在上面）。
        return ""
    if s.height:
        if s.height < min_h:
            return f"画质低于 {min_h}P"
        # 画质上限：4K 对家用带宽和盒子的负担远大于收益，默认砍掉
        if max_h and s.height > max_h:
            return f"画质高于 {max_h}P"
    elif not allow_unknown:
        return "画质未知"
    if s.speed_mbps:
        # 门槛按画质分档，不再一刀切 0.8 Mbps：那个数字连 480P 都勉强，
        # 1080P 标称 1.33 Mbps 的源照样放行，结果就是播一卡一。
        # 取「该档画质所需带宽 × speed_ratio」当底线——留出线路波动的余量，
        # 又不至于把「刚好够」的源全砍光（砍光就只能回落央视频换票）。
        floor = max(min_speed, need_mbps(s.height) * ratio)
        if s.speed_mbps < floor:
            return "速率不达标"
    return ""


def _filter(streams: list[Stream], settings: Settings) -> list[Stream]:
    return [s for s in streams if _filter_reason(s, settings) == ""]


# 同一个最终地址上出现几个不同的台，就判定为广告农场 / 占位源。
# 取 3 而不是 2：两个台偶尔撞一次可能是源作者写错，三个以上只能是故意的。
_SHARED_ENDPOINT_CHANNELS = 3


def _endpoint(url: str) -> str:
    """把地址削成 ``scheme://host/path``，丢掉 query。

    必须丢 query：广告农场给每个频道发的签到参数都不一样（``?app=cdnhk08``、
    ``?app=cdnhk09``），比整条 URL 一条都比不中。
    """
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    return f"{parts.scheme}://{parts.netloc}{parts.path}".lower()


def _drop_shared_endpoints(streams: list[Stream], log: Logger) -> int:
    """把「好几个不同的台落到同一个最终地址」的源整批剔除。

    央视那批 720P 广告源就是这么漏进来的：原始地址各不相同
    （``/cdnlive/cctv4.m3u8``、``/cdnlive/cctv5.m3u8`` …），按 URL 去重一条都抓
    不到，但它们 302 之后全落到同一个 ``/applive/mkt.m3u8``——同一路购物直播。
    一个真实频道不可能跟别的台共用一路流，所以「一址多台」就是广告/占位的指纹。

    只比对 302 之后的**最终**地址，不认任何写死的域名关键字：换个广告农场、
    换套参数也照样能抓出来。
    """
    endpoints: dict[str, set[str]] = {}
    for s in streams:
        if s.custom:
            # 自定义源的地址形态不受我们控制（rtp2http 的 /udp/<组播>、?ch=N 都有），
            # 「一址多台」在这类源上可能只是把组播参数放在 query 里。用户自己加的
            # 源，误杀比放过更让人难受。
            continue
        if s.final_url:
            endpoints.setdefault(_endpoint(s.final_url), set()).add(s.channel)

    bad = {ep for ep, names in endpoints.items() if len(names) >= _SHARED_ENDPOINT_CHANNELS}
    if not bad:
        return 0

    dropped = 0
    for s in streams:
        if s.custom:
            continue
        if s.final_url and _endpoint(s.final_url) in bad:
            s.ok = False
            s.error = "同一个地址被多个台共用（广告/占位源）"
            dropped += 1
    if dropped:
        log(f"[剔除] {dropped} 条源落在同一个购物/占位地址上，已整批丢弃（{len(bad)} 个落点）")
    return dropped


def _probe_candidates(
    candidates: list[Stream], client, settings: Settings, log: Logger,
    *, module: str = "", budget: float | None = None,
    concurrency: int | None = None, priority: set[str] | None = None,
) -> None:
    """探测一个模块的候选，分两拨打：普通源并发，官方源串行。

    官方源（移动/电信 IPTV 的 ``1700xxxxxx`` 账号）按出口 IP 记账，并发几十条
    清单请求就会被限成「302 无限循环」，之后连单条都取不到。所以两拨必须分开，
    不能让 200 多条聚合源把它一起冲掉。

    ``budget`` 传这个模块自己的探测预算（秒）；不传沿用全局 ``probe_budget``。
    预算到点没轮到的流由 :func:`probe_many` 标为「预算截断」，和单条超时区分开。

    ``concurrency`` 给单个模块单独指定并发（默认用全局 ``concurrency``）。
    ``priority`` 是频道名集合（模板里的央视 / 卫视）：聚合源候选多、预算有限时
    先把这些台排前面探测，保证模板频道尽量凑齐，预算不够也先保它们。
    """
    tag = f"探测·{module}" if module else "探测"
    eff_budget = float(settings.probe_budget if budget is None else budget)
    eff_conc = max(1, int(concurrency if concurrency is not None else settings.concurrency))
    official = [s for s in candidates if s.trusted]
    others = [s for s in candidates if not s.trusted]
    if priority and others:
        # sorted 是稳定排序：模板频道排前面，同组内保持原采集顺序
        others = sorted(others, key=lambda s: 0 if (s.channel or "") in priority else 1)

    if others:
        if eff_budget <= 0.05:
            # 模块的份额被前面的模块用完，或全局预算为 0：不再发请求，直接记账
            for s in others:
                s.ok = False
                s.error = s.error or "预算截断"
            log(f"[{tag}] 预算已用完，{len(others)} 条未探测（按不可用处理）")
        else:
            log(
                f"[{tag}] 开始并发探测 {len(others)} 条（并发 {eff_conc}，"
                f"单条上限 {settings.probe_timeout:.0f}s，本模块预算 {eff_budget:.0f}s）"
            )

            def on_progress(done: int, total: int) -> None:
                if done == total or done % max(1, total // 10) == 0:
                    log(f"[{tag}] {done}/{total}")

            def on_stall(pending: int, seconds: float) -> None:
                # 长尾阻塞的实时提示：以前面板停在「297/332」就再没动静，只能干等
                log(f"! [{tag}] {pending} 条已 {seconds:.0f}s 没有返回（慢源，到点会丢弃）")

            probe_many(
                others,
                client,
                concurrency=eff_conc,
                sample_bytes=settings.sample_bytes,
                per_stream_timeout=settings.probe_timeout,
                budget=eff_budget,
                on_progress=on_progress,
                on_stall=on_stall,
            )

    if official:
        try:
            gap = float(settings.get("probe", "official_gap", 1.2))
        except (TypeError, ValueError):
            gap = 1.2
        tries = settings.official_tries_per_channel
        per_item = settings.official_timeout
        streak = settings.official_timeout_streak
        log(
            f"[{tag}] {len(official)} 条串行慢探（每条间隔 {gap:.1f}s，"
            f"单条上限 {per_item:.0f}s，同台最多探 {tries} 条）"
            "——这路一并发就会被 CDN 限成 302 死循环"
        )

        def on_line(stream: Stream, elapsed: float | None, done: int, total: int) -> None:
            # 每条都留一行：面板上「卡住不动」的时候，唯一能定位问题台的信息就是它。
            log(_official_log_line(stream, elapsed, done, total, module or "湖北移动源"))

        def on_official(done: int, total: int) -> None:
            if done == total:
                log(f"[{tag}] 完成 {done}/{total}")

        reason = probe_gentle(
            official,
            client,
            sample_bytes=settings.sample_bytes,
            # 官方源是本省边缘，实测正常几毫秒就回（ztecdn 0.1~0.2s）。5 秒已经是
            # 几十倍余量；再挂着 10 秒，一条死地址就要白等 10 秒，143 条串行能把
            # 整轮更新拖成半小时——面板上就是「卡死不动」。
            per_stream_timeout=per_item,
            gap=gap,
            tries_per_channel=tries,
            timeout_streak=streak,
            on_progress=on_official,
            on_line=on_line,
        )
        if reason:
            log(f"! [{tag}] {reason}")


def _probe_by_module(
    candidates: list[Stream], client, settings: Settings, log: Logger,
    modules: list[str], ledgers: dict[str, dict] | None = None,
    *, priority: set[str] | None = None,
) -> None:
    """按模块顺序逐个探测，每个模块拿自己那份预算。

    模块之间串行、模块内沿用全局并发数：总并发不放大（不更容易触发上游限流），
    而小源的份额有保底，不会被排在前面的千条大源全部吃掉。

    第三方聚合源例外：候选上千条、模板频道要尽量凑齐，所以给它单独的更高并发
    （``agg_concurrency``）和预算保底（``agg_probe_budget``），并把模板频道排在
    探测队列前面。
    """
    by_mod: dict[str, list[Stream]] = {}
    for s in candidates:
        by_mod.setdefault(display_module(s.source), []).append(s)

    sizes = {
        m: sum(1 for s in rows if not s.trusted)
        for m, rows in by_mod.items()
    }
    budgets = _module_probe_budgets({m: n for m, n in sizes.items() if n > 0}, settings)
    total_budget = max(0.0, float(settings.probe_budget))
    started = time.monotonic()

    for m in _order_modules(list(modules) + [x for x in by_mod if x not in modules]):
        rows = by_mod.get(m)
        if not rows:
            continue
        t0 = time.monotonic()
        is_agg = m == "第三方聚合源"
        conc = settings.agg_concurrency if is_agg else None
        if m in budgets:
            remaining = max(0.0, total_budget - (time.monotonic() - started)) if total_budget > 0 else budgets[m]
            share = min(budgets[m], remaining)
        else:
            share = None  # 只有官方源这种串行慢探的模块，不占并发预算
        if is_agg and total_budget > 0:
            agg_budget = float(settings.agg_probe_budget)
            if agg_budget > 0:
                share = max(float(share or 0.0), agg_budget)
        _probe_candidates(
            rows, client, settings, log, module=m, budget=share,
            concurrency=conc, priority=priority if is_agg else None,
        )
        if ledgers is not None and m in ledgers:
            ledgers[m]["probe_budget"] = round(float(share or 0.0), 1)
            ledgers[m]["probe_elapsed"] = round(time.monotonic() - t0, 2)


def _fmt_reasons(counts: dict[str, int]) -> str:
    return "、".join(f"{k} {v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1]) if v)


def _log_module_summary(ledger: dict, log: Logger) -> None:
    """每个模块一条收尾汇总，把采集到产出的账一次说清。"""
    name = str(ledger.get("name") or "")
    parts = [f"采集 {ledger.get('collected', 0)}"]
    if ledger.get("duplicates"):
        parts.append(f"去重后 {ledger.get('deduped', 0)}（重复 {ledger.get('duplicates', 0)}）")
    parts.append(f"探测 {ledger.get('probed', 0)}（通 {ledger.get('probe_ok', 0)}）")
    parts.append(f"过滤后可用 {ledger.get('alive', 0)}")
    parts.append(f"{ledger.get('channels', 0)} 个频道")
    line = f"[汇总·{name}] " + " → ".join(parts)
    dp = ledger.get("dropped_probe") or {}
    df = ledger.get("dropped_filter") or {}
    if dp:
        line += f"；未通过探测：{_fmt_reasons(dp)}"
    if df:
        line += f"；过滤剔除：{_fmt_reasons(df)}"
    errs = ledger.get("errors") or []
    if errs:
        line += f"；错误 {len(errs)} 条"
    log(line)


def _route_through_relay(streams: list[Stream]) -> tuple[int, int]:
    """把可播的流都改成走本机取清单，返回 ``(官方源条数, 普通源条数)``。

    两类分开是有原因的，UA 不一样：

    * 运营商 IPTV 边缘（``trusted`` 或落在 IPv6 上）只认机顶盒同款 UA，用
      ``o:`` 前缀，取清单时用 okhttp；
    * 聚合源、公开转播用采集阶段那个浏览器 UA（采集能取到，说明上游认它），
      用 ``u:`` 前缀。

    **为什么普通源也要走中转**：直连写进订阅的地址是采集那一刻拿到的，之后
    不再变化。聚合源普遍认 UA、按 IP 限流、地址里还带 ``time=`` 时间戳，播放器
    自己拼不出这个请求，撞上校验就 403——表现就是列表能刷出来、点进去报「源
    服务器返回错误」。列表里的 ``#EXTVLCOPT:http-user-agent`` 只有 VLC 认，
    ExoPlayer 系（观屿、影视仓等）直接当注释跳过，所以那行等于没写。

    改由本机取清单之后，用的是已经验证过的那套请求头；分片仍然由播放器直连
    CDN（``direct`` 模式），多一跳内网转发，不改变出口 IP。
    """
    official = plain = 0
    for s in streams:
        if s.slug or not s.url:
            # 已经有 slug（央视频那类只有频道名、播放时现换票），或者根本没地址
            continue
        if s.direct:
            # 裸 TS（rtp2http 那类）：本机转发层只认 m3u8，包成 /live/xxx.m3u8
            # 就是 100% 打不开，只能原地址下发让播放器直连。
            continue
        if s.trusted or needs_relay(s.final_url or s.url):
            s.slug = static_slug(s.url)
            official += 1
        else:
            s.slug = plain_slug(s.url)
            plain += 1
    return official, plain


def _rows_to_channels(rows: list[dict]) -> list[Channel]:
    """把 result.json 的频道条目还原成 Channel，仅用于增量更新回写。

    service._channels_from_result 也有同样的活，但它在 service 层、还丢了
    grade/source 等只在写盘时用到的字段；这里就地还原一份完整的，避免
    增量更新把别的模块条目回写后掉字段。缺 slug 又没 url 的条目跳过。
    """
    out: list[Channel] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        streams: list[Stream] = []
        for item in row.get("streams") or []:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "")
            slug = str(item.get("slug") or "")
            if not url and not slug:
                continue
            streams.append(
                Stream(
                    url=url,
                    slug=slug,
                    tvg_id=str(item.get("tvg_id") or ""),
                    height=int(item.get("height") or 0),
                    width=int(item.get("width") or 0),
                    codec=str(item.get("codec") or ""),
                    bandwidth=int(item.get("bandwidth_kbps") or 0) * 1000,
                    speed_mbps=float(item.get("speed_mbps") or 0),
                    delay_ms=int(item.get("delay_ms") or 0),
                    segment_duration=float(item.get("segment_duration") or 0),
                    source=str(item.get("source") or ""),
                    stale=bool(item.get("stale")),
                    note=str(item.get("note") or ""),
                    custom=bool(item.get("custom")),
                    direct=bool(item.get("direct")),
                )
            )
        name = str(row.get("name") or "")
        if name and streams:
            out.append(Channel(name=name, group=str(row.get("group") or "未分组"), streams=streams))
    return out


def _merge_module_result(
    settings: Settings, fresh: list[Channel], module: str, log: Logger,
) -> tuple[list[Channel], dict]:
    """增量更新：只替换目标模块，其它模块原样保留。

    从上一轮 result.json 读回所有频道，丢掉属于 ``module`` 的旧条目，换成这轮
    新采到的；其余模块一个字段都不动。返回合并后的频道和上一轮的 report，
    供调用方把统计数字也合并回去（面板的统计卡不能因为只更了一个源就归零）。
    """
    module = display_module(module)
    prev = load_result(settings) or {}
    prev_report = prev.get("report") or {}
    kept = [
        ch for ch in _rows_to_channels(prev.get("channels") or [])
        if display_module(ch.group) != module
    ]
    if not fresh:
        log(f"[增量] 模块「{module}」本轮没有采到可用频道，保留上一轮该模块数据")
        # 新结果为空时整组保留旧的，绝不让点一次更新就把这个模块清空
        kept = _rows_to_channels(prev.get("channels") or [])
    else:
        log(f"[增量] 模块「{module}」替换 {len(fresh)} 个频道，其它模块原样保留")
    return kept + fresh, prev_report


def _merge_module_report(report: RunReport, prev: dict, module: str) -> None:
    """把增量这一轮的统计并回上一轮：总数/分组数沿用上一轮，来源列表只换目标模块。"""
    report.scope_module = module
    report.collected = int(prev.get("collected") or 0) + report.collected
    report.probed = int(prev.get("probed") or 0) + report.probed
    report.alive = int(prev.get("alive") or 0) + report.alive
    report.channels_total = int(prev.get("channels_total") or 0) + report.channels_total
    report.channels_matched = int(prev.get("channels_matched") or 0) + report.channels_matched
    old_sources = [
        row for row in (prev.get("sources") or [])
        if display_module(str(row.get("name") or "")) != module
    ]
    report.sources = old_sources + report.sources
    report.missing = list(prev.get("missing") or []) + report.missing
    # 分模块台账：只换目标模块那一份，其它模块沿用上一轮
    prev_mods = [
        row for row in (prev.get("modules") or [])
        if isinstance(row, dict) and str(row.get("name") or "")
    ]
    new_mods = [row for row in (report.modules or []) if isinstance(row, dict)]
    new_names = {str(row.get("name") or "") for row in new_mods}
    merged: list[dict] = []
    for row in prev_mods:
        name = str(row.get("name") or "")
        if name == module or name in new_names:
            continue
        merged.append(row)
    merged.extend(new_mods)
    report.modules = merged


def _merge_skipped_result(
    settings: Settings, fresh: list[Channel], skip_modules: list[str] | tuple[str, ...], log: Logger,
) -> tuple[list[Channel], dict]:
    """全量更新里跳过的模块（如按独立整点更新的央视频）：沿用上一轮频道，其它照常替换。

    和 ``_merge_module_result`` 相反：那边是只替换一个模块，这边是只保留几个模块。
    """
    prev = load_result(settings) or {}
    skip = {display_module(str(x).strip()) for x in skip_modules if str(x).strip()}
    keep = [ch for ch in _rows_to_channels(prev.get("channels") or []) if display_module(ch.group) in skip]
    log(
        f"[增量] 模块 {'、'.join(sorted(skip))} 由独立时段更新，本轮全量沿用上一轮 "
        f"{len(keep)} 个频道，其它模块照常刷新"
    )
    return keep + fresh, prev.get("report") or {}


def _merge_skipped_report(
    report: RunReport, prev: dict, skip_modules: list[str] | tuple[str, ...],
) -> None:
    """把全量更新里跳过模块的统计补回本轮报告：总数近似为全局，台账换回旧的那一份。"""
    skip = {display_module(str(x).strip()) for x in skip_modules if str(x).strip()}
    if not skip:
        return
    prev_mods = [
        row for row in (prev.get("modules") or [])
        if isinstance(row, dict) and display_module(str(row.get("name") or "")) in skip
    ]
    new_mods = [
        row for row in (report.modules or [])
        if isinstance(row, dict) and display_module(str(row.get("name") or "")) not in skip
    ]
    report.modules = prev_mods + new_mods
    for key in ("collected", "probed", "alive"):
        extra = sum(int(row.get(key) or 0) for row in prev_mods)
        setattr(report, key, int(getattr(report, key) or 0) + extra)
    old_sources = [
        row for row in (prev.get("sources") or [])
        if display_module(str(row.get("name") or "")) in skip
    ]
    report.sources = old_sources + list(report.sources or [])


def run_update(
    settings: Settings,
    log: Logger | None = None,
    *,
    only_module: str = "",
    skip_modules: list[str] | tuple[str, ...] = (),
    measure: bool = False,
) -> RunReport:
    """跑一轮更新。

    ``only_module`` 指定时只重采这一个模块，其它模块沿用上一轮结果。
    ``skip_modules`` 反过来：全量更新时跳过这些模块，沿用上一轮结果（给
    「央视频按独立整点更新」用）。``measure=True`` 时才做真实抽测（码率/测速）。
    """
    log = log or _noop
    report = RunReport(started_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    if only_module:
        report.scope_module = only_module
    started = time.monotonic()

    # 容器里挂着的旧默认模板不会随镜像更新，这里补一刀（用户改过的不动）
    if upgrade_channels(settings.channels_file):
        log(f"[模板] 旧版默认频道模板已换成新版：{settings.channels_file}")
    # 同理：旧默认采集源（走央视频接口，会被按 IP 限流）换成静态开放源。
    # 不换的话，宿主机上那份旧 sources.toml 会一直盖着镜像里的新配置，
    # 删容器重建也没用——起来的还是那个被限流的源。
    if upgrade_sources(settings.sources_file):
        log(f"[源] 旧版默认采集源已换成新版（含官方直连）：{settings.sources_file}")
    if append_public_sources(settings.sources_file):
        log("[源] 已补上两条公开转播源（你原有的配置未改动，标记后不再重复添加）")
    if prune_demo_sources(settings.sources_file):
        log("[源] 已清掉模板里没用的占位源（本地源目录 / 我的订阅 / 三个示例）")
    if settings.config_upgraded:
        log("[配置] 画质上限已从 1080 放开到 4K —— 官方源常常只有 4K 一路")

    # 自动按省取源：唯一会联网的一步，有 24 小时缓存；失败只写一行日志，
    # 绝不影响后面那些源。放在这里而不是 load_sources()，是为了让测试、
    # 面板、CLI 调 load_sources() 时保持零网络。
    # 单独更新「本省官方源」时强制重拉清单（忽略 24h 缓存），其余场景照旧用缓存。
    autoregion.refresh(settings, log, force=(only_module in ("本省官方源", autoregion.AUTO_SOURCE_NAME)))

    template = load_channels(settings.channels_file)
    if not template:
        log(f"! 频道模板为空：{settings.channels_file}")
        return report
    log(f"[模板] 载入 {len(template)} 个频道（只用于归一化名字，不再裁台）")

    sources = load_sources(settings, log)
    if only_module:
        # 只保留属于目标模块的源：内置模块按展示名归一后比对，单源模块名字相等即命中。
        # 注意这一步在 disabled 标记之前，面板刚打开开关就会写进 settings，所以
        # 新打开的模块此时 enabled=True，会正常被采进来。
        sources = [s for s in sources if display_module(str(s.get("name") or "").strip()) == only_module]
        if not sources:
            log(f"[增量] 模块「{only_module}」没有可用采集源，本轮什么都没动")
            report.published = _previous_published(settings)
            # 统计沿用上一轮，别让面板因为一次空更新把全局数字清零
            prev = (load_result(settings) or {}).get("report") or {}
            for key in ("collected", "probed", "alive", "channels_total", "channels_matched"):
                setattr(report, key, int(prev.get(key) or 0))
            report.sources = list(prev.get("sources") or [])
            report.missing = list(prev.get("missing") or [])
            return report
    elif skip_modules:
        # 全量更新里跳过按独立整点更新的模块（央视频）：本轮不采它的源，
        # 频道和统计沿用上一轮，其它模块照常刷新。
        skipped = {display_module(str(x).strip()) for x in skip_modules if str(x).strip()}
        kept = [
            s for s in sources
            if display_module(str(s.get("name") or "").strip()) not in skipped
        ]
        if len(kept) != len(sources):
            log(
                f"[跳过] 模块 {'、'.join(sorted(skipped))} 按独立整点更新，"
                f"本轮全量不采它（跳过 {len(sources) - len(kept)} 个源）"
            )
        sources = kept
        if not sources:
            # 除了跳过的模块没有别的源可采：整轮保持上一轮结果不动
            log("[跳过] 本轮没有其它可采的源，保留上一轮结果不动")
            report.published = _previous_published(settings)
            prev = (load_result(settings) or {}).get("report") or {}
            for key in ("collected", "probed", "alive", "channels_total", "channels_matched"):
                setattr(report, key, int(prev.get(key) or 0))
            report.sources = list(prev.get("sources") or [])
            report.missing = list(prev.get("missing") or [])
            report.modules = list(prev.get("modules") or [])
            return report
    measure_round = bool(measure)
    if measure_round:
        # 定时抽测：主源临时打开 resolve + verify_segment，去取真实地址并测速。
        # 只在调度器选定的整点触发，平时轮次保持零请求，不会把限流常态化。
        sources = _enable_measure(sources)
        log("[抽测] 本轮开启真实测速（定时抽测时段）")
    collectors = build_collectors(sources)
    if not collectors:
        log("! 没有启用的采集源，请检查 config/sources.toml")
        return report
    # 同一模块的采集器排在一起：日志、台账、预算都按模块成段，不交错
    collectors = _order_collectors(collectors)

    raw_streams, source_stats = _collect(settings, collectors, log)
    report.sources = source_stats
    report.collected = len(raw_streams)

    # 分模块台账：每个展示模块一本账，从采集一直记到产出频道
    ledgers: dict[str, dict] = {}
    module_names: list[str] = []

    def _ledger(name: str) -> dict:
        if name not in ledgers:
            ledgers[name] = _new_ledger(name)
            module_names.append(name)
        return ledgers[name]

    for row in source_stats:
        mod = str(row.get("module") or display_module(str(row.get("name") or "")))
        L = _ledger(mod)
        L["collectors"].append(
            {k: row.get(k) for k in ("name", "type", "count", "elapsed", "error")}
        )
        if row.get("error"):
            L["errors"].append(f"{row.get('name')}：{row.get('error')}")
        for note in row.get("notes") or []:
            if str(note).strip():
                L["notes"].append(str(note))
    for s in raw_streams:
        _ledger(display_module(s.source))["collected"] += 1
    module_names[:] = _order_modules(module_names)

    if not raw_streams:
        report.modules = [ledgers[m] for m in module_names if m in ledgers]
        report.published = _previous_published(settings)
        if only_module:
            # 目标模块一条都没采到：列表不覆盖（其它模块原样在盘上），
            # 统计也沿用上一轮，避免面板把全局数字清零。
            prev = (load_result(settings) or {}).get("report") or {}
            for key in ("probed", "alive", "channels_total", "channels_matched"):
                setattr(report, key, int(prev.get(key) or 0))
            old_sources = [
                row for row in (prev.get("sources") or [])
                if display_module(str(row.get("name") or "")) != only_module
            ]
            report.sources = old_sources + source_stats
            report.missing = list(prev.get("missing") or [])
        log("! 采集结果为空，保留上一次的列表，终止")
        return report

    streams = _dedupe(raw_streams)
    report.collected = len(streams)
    for s in streams:
        _ledger(display_module(s.source))["deduped"] += 1
    for L in ledgers.values():
        L["duplicates"] = max(0, int(L["collected"]) - int(L["deduped"]))
    log(f"[去重] {len(raw_streams)} → {len(streams)} 条")

    matcher = ChannelMatcher(template)
    matched_by: dict[str, int] = {}
    _assign_all(streams, matcher, log, matched_by)
    for m, n in matched_by.items():
        _ledger(m)["matched"] = n

    # 模块模式下所有采集到的流都是输出候选，不再按模板裁掉「没写过名字的台」。
    candidates = streams
    report.probed = len(candidates)
    if candidates and bool(settings.get("probe", "enabled", True)):
        client = build_client(
            user_agent=settings.user_agent,
            timeout=settings.timeout,
            retries=1,  # 探测阶段不做重试，靠并发量换速度
            proxy=settings.proxy,
        )
        # 按模块顺序逐个探测，每个模块一份自己的预算（小源不会被大源挤掉）
        # 模板里的频道名集合传给聚合源：预算有限时优先探央视 / 卫视，尽量凑齐
        priority_names = {ch.name for ch in template}
        _probe_by_module(
            candidates, client, settings, log, module_names, ledgers,
            priority=priority_names,
        )
    else:
        for s in candidates:
            s.ok = True

    _drop_shared_endpoints(candidates, log)

    # 历史成绩：先记账再回填。排序（Channel.accept）在下面，所以这里必须排好
    # 顺序——先 record 会把本轮结果也算进去，等于「这一轮通了就加一分」，
    # 那和一个台只写一行列表的初衷是矛盾的。所以顺序是：读旧账 → 回填本轮排序
    # 用的分数 → 再把本轮结果记进账本。
    book = history.load(settings)
    history.apply(candidates, book)
    alive = _filter([s for s in candidates], settings)
    report.alive = len(alive)

    # 探测/过滤结果按模块记账：失败原因按类归并，和「未探测」区分开
    for s in candidates:
        L = _ledger(display_module(s.source))
        L["probed"] += 1
        if s.ok:
            L["probe_ok"] += 1
            reason = _filter_reason(s, settings)
            if reason:
                d = L["dropped_filter"]
                d[reason] = d.get(reason, 0) + 1
        else:
            key = _probe_reason(s.error)
            d = L["dropped_probe"]
            d[key] = d.get(key, 0) + 1
    for s in alive:
        _ledger(display_module(s.source))["alive"] += 1

    # 只记真的探测过的条目：官方源失败多半是出口被限流，记进账本会把它自己
    # 打成低分（history.record 内部已跳过 trusted）。
    history.record(settings, candidates, book)

    # 抽测数据落地：抽测轮把真实测速结果存进缓存；非抽测轮把历史测速回填，
    # 让面板持续显示码率/测速而不是永远「未测速」。
    if measure_round:
        _extract_measure(alive, settings)
    else:
        _apply_measure_cache(alive, settings)

    log(
        f"[过滤] 可用 {len(alive)} 条"
        f"（画质 {settings.min_height}~{settings.max_height}P，"
        f"速率门槛为该档画质的 {int(settings.speed_ratio * 100)}%、最低 {settings.min_speed_mbps}Mbps；"
        f"第三方聚合源放宽为 {settings.agg_min_height}P 起、"
        f"{int(settings.agg_speed_ratio * 100)}% / {settings.agg_min_speed_mbps}Mbps 起、允许分辨率未知）"
    )

    routed_official, routed_plain = _route_through_relay(alive)
    if routed_plain:
        log(
            f"[中转] {routed_official} 条官方源 + {routed_plain} 条聚合源改由本机取清单"
            "（播放器只连分片，不再自己带 UA 去要被拒的清单）"
        )

    # 按源条目分组输出：每个模块一个 group，模块内同名频道的多条线路聚在一起
    # 走同一条频道级地址，点播失败时只在这个模块内部换线，不串到别的模块。
    channels = _module_channels(
        alive, settings.max_per_channel, log, template=template,
        agg_max_streams=settings.agg_max_per_channel,
    )
    for ch in channels:
        _ledger(display_module(ch.group))["channels"] += 1
    _carry_over(settings, channels, log)
    # 统计先按「本轮新采到的」记，增量模式下面再和上一轮合并成面板要的全局数
    report.channels_total = len(channels)
    report.channels_matched = len([c for c in channels if c.streams])

    # 每个模块一条收尾汇总（日志按模块成段），台账写进 report.modules
    for m in module_names:
        L = ledgers.get(m)
        if not L:
            continue
        L["elapsed"] = round(
            sum(float(c.get("elapsed") or 0) for c in L["collectors"])
            + float(L.get("probe_elapsed") or 0),
            2,
        )
        _log_module_summary(L, log)
    report.modules = [ledgers[m] for m in module_names if m in ledgers]

    prev_report: dict = {}
    if only_module:
        channels, prev_report = _merge_module_result(settings, channels, only_module, log)
    elif skip_modules:
        channels, prev_report = _merge_skipped_result(settings, channels, skip_modules, log)
        report.channels_total = len(channels)
        report.channels_matched = len([c for c in channels if c.streams])

    out_dir = settings.data_dir
    m3u_path = out_dir / "result.m3u"
    txt_path = out_dir / "result.txt"
    json_path = out_dir / "result.json"

    summary = writers.summarize(channels)
    report.finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    report.elapsed = time.monotonic() - started

    prev_published = _previous_published(settings)
    if summary["streams"] == 0 and prev_published > 0:
        # 上游集体抽风或被限流时也会走到这里。宁可留着上一轮能用的列表，
        # 也不能把它覆盖成空文件——那会让正在播的客户端当场全断。
        report.published = prev_published
        if report.scope_module:
            report.collected = 0
            report.probed = 0
            report.alive = 0
            report.channels_total = 0
            report.channels_matched = 0
            report.sources = []
        log("! 本轮 0 条可用流，保留上一次的列表不覆盖，下一轮再试")
        return report

    report.published = writers.write_m3u(
        channels,
        m3u_path,
        epg_url=settings.epg_url,
        logo_base=settings.logo_base,
        relay_base=settings.public_url,
        lines_per_channel=settings.lines_per_channel,
        failover=settings.failover,
    )
    writers.write_txt(channels, txt_path, relay_base=settings.public_url,
                      lines_per_channel=settings.lines_per_channel,
                      failover=settings.failover)
    if only_module:
        # published 上面已按合并后的完整列表算好，不再叠加；其余统计项才合并
        _merge_module_report(report, prev_report, only_module)
    elif skip_modules:
        _merge_skipped_report(report, prev_report, skip_modules)
    writers.write_json(channels, json_path, report)
    writers.write_json(channels, out_dir / "latest.json", report)
    log(
        f"[完成] {summary['channels']} 个频道 / {summary['streams']} 条流，"
        f"画质分布 {summary['by_grade']}，耗时 {report.elapsed:.1f}s"
    )
    log(f"[输出] {m3u_path}")
    if not summary["streams"]:
        log("! 没有可用结果：检查探测门槛、模板频道名是否与源一致")
    return report


def _previous_published(settings: Settings) -> int:
    """上一轮发布了几条，用于判断能不能拿旧列表顶着。"""
    try:
        return int((load_result(settings).get("report") or {}).get("published") or 0)
    except (TypeError, ValueError):
        return 0


def _carry_over(settings: Settings, channels: list[Channel], log: Logger) -> int:
    """本轮没取到的台，把上一轮能用的条目补回来。

    上游是按出口 IP 限流的，同一轮里总有七八个台被 403 打下来。这些台上一轮明明
    是好的，直接从列表里抹掉的话，播放器里就整台消失——那正是「好多台根本没拉
    取到」的观感。

    列表里的地址是中转地址（/live/<slug>.m3u8），播放时由中转层**实时**换票，
    所以这里只要保住「这个台存在」这一条就够了，旧地址过不过期都不影响。
    上一轮本身就有的台才补，源里从来没有的台不会凭空多出一个点进去报错的条目。
    """
    prev = load_result(settings) or {}
    old_rows = prev.get("channels") or []
    if not old_rows:
        return 0

    generated = str(prev.get("generated_at") or "")
    try:
        age_h = (datetime.now() - datetime.strptime(generated, "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600
    except ValueError:
        age_h = 0.0
    if age_h > _CARRY_MAX_HOURS:
        log(f"[继承] 上一轮结果已是 {age_h:.1f} 小时前，地址大概率失效，跳过")
        return 0

    # 模块模式下同一个台名可能属于好几个源，必须连模块名一起认，
    # 否则「咪咕视频」的空台会继承到「运营商官方源」的地址上。
    old = {
        (str(c.get("group") or ""), str(c.get("name") or "")): c
        for c in old_rows
    }
    limit = settings.max_per_channel
    filled: list[str] = []
    for ch in channels:
        if ch.streams:
            continue
        row = old.get((ch.group, ch.name))
        if not row:
            continue
        streams: list[Stream] = []
        for item in row.get("streams") or []:
            slug = str(item.get("slug") or "").strip()
            if not slug:
                continue
            # 落盘用的是 bandwidth_kbps，读回来换算成 bps
            kbps = int(item.get("bandwidth_kbps") or 0)
            streams.append(
                Stream(
                    url=str(item.get("url") or ""),
                    raw_name=ch.name,
                    group=ch.group,
                    slug=slug,
                    tvg_id=str(item.get("tvg_id") or ""),
                    width=int(item.get("width") or 0),
                    height=int(item.get("height") or 0),
                    bandwidth=int(item.get("bandwidth") or kbps * 1000),
                    codec=str(item.get("codec") or ""),
                    segment_duration=float(item.get("segment_duration") or 0.0),
                    playlist_only=True,
                    stale=True,
                    ok=True,
                    note="本轮上游未响应，播放时重新换地址",
                )
            )
            if len(streams) >= limit:
                break
        if streams:
            ch.streams = streams
            filled.append(ch.name)

    if filled:
        log(f"[继承] {len(filled)} 个台本轮没取到，沿用上一轮条目：" + "、".join(filled[:12])
            + ("…" if len(filled) > 12 else ""))
    return len(filled)


_CARRY_MAX_HOURS = 6.0


def _covered_by_upstream(name: str, keys: list[str]) -> bool:
    """模板里的名字，上游有没有对应频道。

    两边都归一化后再比，而且要能双向容纳：模板写 CCTV-1、源里叫 cctv1综合，
    模板的 key 是源 key 的前缀。数字边界要卡住，否则 cctv1 会把 cctv11 也算上。
    """
    from .normalize import normalize

    key = normalize(name)
    if not key:
        return False
    for other in keys:
        if other == key:
            return True
        for short, long_ in ((key, other), (other, key)):
            if not long_.startswith(short):
                continue
            rest = long_[len(short):]
            if not rest[:1].isdigit():
                return True
    return False


def _missing(channels: list[Channel]) -> list[dict]:
    """哪些台这轮没拿到，以及原因。

    区分「上游根本没有这个台」和「这轮被限流打下来」很重要：前者该从模板里删掉，
    后者等下一轮就好。混在一起说「有 10 个台缺失」，用户只能干瞪眼。
    """
    empty = [ch for ch in channels if not ch.streams]
    if not empty:
        return []
    try:
        from . import ysp
        from .normalize import normalize

        keys = [normalize(row[1]) for row in ysp.CHANNELS]
        keys = [k for k in keys if k]
    except Exception:  # noqa: BLE001
        keys = []

    out: list[dict] = []
    for ch in empty:
        unknown = bool(keys) and not _covered_by_upstream(ch.name, keys)
        out.append(
            {
                "name": ch.name,
                "group": ch.group,
                "reason": "上游没有这个台" if unknown else "本轮没取到（限流或临时故障）",
            }
        )
    return out


def load_result(settings: Settings) -> dict:
    path = settings.data_dir / "latest.json"
    if not path.exists():
        return {}
    import json

    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


__all__ = ["run_update", "load_sources", "load_result", "SubscriptionCollector", "parse_list", "Path"]
