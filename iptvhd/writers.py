"""结果输出：m3u / txt / json。"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from .models import Channel, RunReport, Stream
from .relay import channel_slug


def failover_key(channel: Channel, lines_per_channel: int = 1) -> str:
    """这个台该不该换成一个「多线路自动切换」的本机地址。

    条件三条，缺一不可：

    * 列表里只写一行。``lines_per_channel > 1`` 是用户主动要「手动切线路」，
      那时多行指向同一个地址反而没得切，保持原样；
    * **排第一的那条不是「强制直连」**。只有自定义源会设这个标记
      （``custom.apply_mode`` 是唯一的赋值点），所以这一条只影响自定义源：
      选了「强制直连」就是明确表态「播放器自己连这个地址，不要经本机」。
      塌缩成 ``/live/c:`` 会把这个选择覆盖掉，而分组名仍显示自定义源，用户
      只能看到地址莫名变成了 NAS——2026-12-04 外省用户报的就是这个；
    * 至少有一条真地址（``http``）。全是「只登记了频道、播放时现换票」的
      那种，线路表里没有可比的东西，交给原来的解析器更省事。

    剩下的「至少有两条可用线路」仍然保留：只有一条时换地址没有收益，只会
    把清单请求从播放器挪到本机。

    满足条件时返回频道级 slug，列表里就写 ``/live/c:<频道名>.m3u8``。这个地址
    不随更新变化，播放器收藏的、正在播的都一直有效；具体走哪条线路由中转层
    现场决定，一条被拒就换下一条，播放器那边完全无感。
    """
    if lines_per_channel > 1:
        return ""
    usable = [s for s in channel.streams if s.url or s.slug]
    if len(usable) < 2:
        return ""
    # 「强制直连」优先于自动换线：用户的选择不能被优化掉。
    if usable[0].direct:
        return ""
    if not any(str(s.url).lower().startswith("http") for s in usable):
        return ""
    # 模块名进 slug：同一个台在「咪咕视频」和「运营商官方源」里各有一组线路，
    # 必须各用各的换线地址，不能在某个分组里点到另一个模块的源。
    return channel_slug(channel.name, channel.group)


def _play_url(stream: Stream, relay_base: str, channel_key: str = "") -> str:
    """有 slug 就给本机地址。

    直连地址对 UA 敏感、且有寿命；走本机下发清单后播放器用什么客户端都能放，
    地址也不会过期。没有对外地址时给相对路径——播放器按 m3u 所在地址解析，
    少数不解析相对路径的播放器由服务端现拼时补全（``/playlist.m3u`` 走的就是
    这条路径）。只有完全没有 slug 的流才退回它自己的地址。

    ``channel_key`` 是频道级 slug：给了就用它，让同一个台的所有线路共用这一个
    对外地址，线路切换在中转层内部完成。

    **有 slug 的流绝不退回 ``stream.url``**：央视频那些台的 url 是「抽测轮」
    临时换来的票，寿命只有几小时。写进列表就是一条死链——播放器打开只看到
    黑屏，而且卡片上还显示着画质和码率，很容易以为是源不好。
    """
    key = channel_key or stream.slug
    if key:
        base = relay_base.rstrip("/") if relay_base else ""
        if base:
            return f"{base}/live/{key}.m3u8"
        return f"/live/{key}.m3u8"
    return stream.url


def _atomic_write(path: Path, text: str) -> None:
    """先写临时文件再替换，避免播放器读到写了一半的列表。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=path.suffix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _logo(channel: Channel, logo_base: str, remote: str = "") -> str:
    """台标地址。

    ``remote`` 是「已经验证过有图的公网直链」，非空时优先用它。存在的理由
    只有一个：飞牛影视由**它自己的服务端**拉台标且不接私网地址，局域网订阅
    里写本机 ``/logo/`` 就全是灰块。给了 ``remote`` 就把这条直链写出去，
    播放地址不受影响。空串时行为和以前完全一致。


    配了 ``logo_base``（服务端渲染订阅时就是本机 ``/logo``）就**一律指向本机**，
    不再把来源的 ``tvg-logo`` 原样写出去。原因有三个，都是实测踩过的：

    - 上游图床认 UA，不带 UA 的请求直接 403，而电视盒子、部分播放器加载
      图标时根本不带 UA；
    - 上游地址里是**没编码的中文**（``/湖北公共.png``），播放器不保证会替
      我们做 percent-encoding，请求就废了；
    - 一次要拉八九十个图标，直连图床容易被限流，失败的那批不会自己重试。

    改走本机以后，播放器看到的是 ``/logo/%E6%B9%96...png`` 这种规规矩矩的
    编码地址，图由服务端取一次存本地，第二次就是本地文件。走反向代理到外网
    也不会因为图床被墙而丢台标。

    没有 ``logo_base`` 时（离线生成静态 m3u）才退回来源自带的地址——那种
    场合没有服务端可以代取，直链是唯一选择。
    """
    base = (logo_base or "").rstrip("/")
    if remote:
        return remote
    if base and channel.name:
        return f"{base}/{quote(channel.name)}.png"
    for s in channel.streams:
        if s.logo:
            return s.logo
    return ""


def render_m3u(
    channels: list[Channel],
    *,
    epg_url: str = "",
    logo_base: str = "",
    multi_source_mark: bool = True,
    relay_base: str = "",
    tvg_ids: dict | None = None,
    lines_per_channel: int = 1,
    failover: bool = True,
    group_override: str = "",
    logo_remote: dict[str, str] | None = None,
) -> tuple[str, int]:
    """生成 m3u 文本，返回 ``(内容, 条数)``。

    服务端拿它在每次请求时现拼，这样「对外地址」改了立刻生效，
    不用等下一轮更新把 result.m3u 重写一遍。

    ``tvg_ids`` 是「频道名 → 节目单里的频道 id」，拿到了才写得对得上节目单。

    ``lines_per_channel`` 是每个台在列表里写几行，默认 **1**。以前把保留的
    几条备用线路全写出去，VLC 这类播放器会老老实实列成好几行，看着就是一排
    重复台（观屿会按台名归并，所以那边看不出来）。备用线路仍然留在内部，
    要手动切线路的把这里调到 2~4。

    ``failover`` 打开时，有多条线路的台改用一个固定的本机地址
    （``/live/c:<台名>.m3u8``），线路切换由中转层内部完成——这样「只写一行」
    不会变成「一条挂了就播不了」。

    ``group_override`` 只改 M3U 里 group-title 的显示名，不改 Channel.group——
    线路表按真实 group 建索引，改写会让 /live/c:... 找不到线路。派生视图
    （少儿订阅）用它把散落各模块的少儿台统一显示成一个分组。

    ``logo_remote`` 是「频道名 → 已验证的公网台标直链」，只在飞牛影视开关
    打开时传。命中的台写公网直链，没命中的照旧写 ``logo_base``。
    """
    lines = []
    head = "#EXTM3U"
    if epg_url:
        # 两种写法播放器认的不一样，一起给不冲突
        head += f' x-tvg-url="{epg_url}" url-tvg="{epg_url}"'
    lines.append(head)

    count = 0
    ids = tvg_ids or {}
    for ch in channels:
        if not ch.streams:
            continue
        logo = _logo(ch, logo_base, (logo_remote or {}).get(ch.name, ""))
        key = failover_key(ch, lines_per_channel) if failover else ""
        picked = ch.streams[: max(1, lines_per_channel)]
        # 走转发时，同一个台的多个源会塌缩成同一个地址；重复条目会让
        # 播放器在两条一模一样的记录之间来回跳，先去掉。去重后再决定
        # 标注形式——播放器实际看到几行，就按几行算单/多线路。
        visible: list[tuple[Stream, str]] = []
        seen: set[str] = set()
        for stream in picked:
            target = _play_url(stream, relay_base, key)
            if target in seen:
                continue
            seen.add(target)
            visible.append((stream, target))
        multi = len(visible) > 1
        for stream, target in visible:
            # 两种形式刻意区分：多线路用「·1080P」标注每条线路，
            # 单线路用「 [1080P]」，看台名就知道这台有没有得切。
            suffix = ""
            if multi_source_mark and stream.height:
                suffix = f"·{stream.grade}" if multi else f" [{stream.grade}]"
            tvg_id = ids.get(ch.name) or ch.streams[0].tvg_id or ch.name
            attrs = [
                f'tvg-id="{_attr(tvg_id)}"',
                f'tvg-name="{_attr(ch.name)}"',
                f'group-title="{_attr(group_override or ch.group)}"',
            ]
            if logo:
                attrs.append(f'tvg-logo="{_attr(logo)}"')
            lines.append(f'#EXTINF:-1 {" ".join(attrs)},{ch.name}{suffix}')
            if stream.user_agent and not (relay_base and stream.slug):
                lines.append(f"#EXTVLCOPT:http-user-agent={stream.user_agent}")
            lines.append(target)
            count += 1

    return "\n".join(lines) + "\n", count


def write_m3u(
    channels: list[Channel],
    path: Path,
    *,
    epg_url: str = "",
    logo_base: str = "",
    multi_source_mark: bool = True,
    relay_base: str = "",
    tvg_ids: dict | None = None,
    lines_per_channel: int = 1,
    failover: bool = True,
) -> int:
    """生成 m3u 文件。返回写入的流条数。"""
    text, count = render_m3u(
        channels,
        epg_url=epg_url,
        logo_base=logo_base,
        multi_source_mark=multi_source_mark,
        relay_base=relay_base,
        tvg_ids=tvg_ids,
        lines_per_channel=lines_per_channel,
        failover=failover,
    )
    _atomic_write(path, text)
    return count


def render_txt(channels: list[Channel], *, relay_base: str = "",
               lines_per_channel: int = 1, failover: bool = True) -> tuple[str, int]:
    """生成 txt 列表（按分组分段），返回 ``(内容, 条数)``。"""
    lines: list[str] = []
    count = 0
    current_group = None
    for ch in channels:
        if not ch.streams:
            continue
        if ch.group != current_group:
            current_group = ch.group
            lines.append(f"{ch.group},#genre#")
        key = failover_key(ch, lines_per_channel) if failover else ""
        for stream in ch.streams[: max(1, lines_per_channel)]:
            lines.append(f"{ch.name},{_play_url(stream, relay_base, key)}")
            count += 1
    return "\n".join(lines) + "\n", count


def write_txt(channels: list[Channel], path: Path, *, relay_base: str = "",
              lines_per_channel: int = 1, failover: bool = True) -> int:
    """生成 txt 列表文件。"""
    text, count = render_txt(channels, relay_base=relay_base,
                             lines_per_channel=lines_per_channel, failover=failover)
    _atomic_write(path, text)
    return count


def write_json(channels: list[Channel], path: Path, report: RunReport | None = None) -> None:
    payload = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "report": report.as_dict() if report else {},
        "channels": [
            {
                "name": ch.name,
                "group": ch.group,
                "streams": [
                    {
                        "url": s.url,
                        # slug 必须落盘：服务端要靠它把播放地址拼成 /live/<slug>.m3u8
                        "slug": s.slug,
                        "tvg_id": s.tvg_id,
                        "height": s.height,
                        "width": s.width,
                        "grade": s.grade,
                        "codec": s.codec,
                        "bandwidth_kbps": round(s.bandwidth / 1000) if s.bandwidth else 0,
                        "speed_mbps": s.speed_mbps,
                        "delay_ms": s.delay_ms,
                        "segment_duration": round(s.segment_duration, 2),
                        "source": s.source,
                        # 本轮上游没响应、沿用上一轮条目：中转层播放时会重新换地址
                        "stale": s.stale,
                        "note": s.note,
                        # 自定义源的两个标记必须落盘：增量更新时别的模块条目会从
                        # 这里还原再回写，丢了 direct 就会被包成 /live/ 而打不开
                        "custom": s.custom,
                        "direct": s.direct,
                    }
                    for s in ch.streams
                ],
            }
            for ch in channels
            if ch.streams
        ],
    }
    _atomic_write(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _attr(value: str) -> str:
    return (value or "").replace('"', "").replace("\n", " ")


def summarize(channels: list[Channel]) -> dict:
    total = sum(len(c.streams) for c in channels)
    by_grade: dict[str, int] = {}
    for ch in channels:
        for s in ch.streams:
            by_grade[s.grade] = by_grade.get(s.grade, 0) + 1
    return {
        "channels": len([c for c in channels if c.streams]),
        "streams": total,
        "by_grade": by_grade,
    }


__all__ = ["render_m3u", "render_txt", "write_m3u", "write_txt", "write_json", "summarize", "Stream"]
