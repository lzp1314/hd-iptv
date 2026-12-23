const $ = (id) => document.getElementById(id);
let cache = [];
let cacheKey = "";
let settings = {};
let settingsDirty = false;
// 模块卡片正在被拖动排序：这期间暂停整块重绘，免得轮询把正拖着的卡片重建掉
let moduleDragging = false;
// 飞牛台标开关自己会上保存，保存的往返途中不能被轮询按旧值把勾抹掉。
// 保存成功后还要再宽限几秒：这一轮轮询可能是在 POST 之前发出去的，带回来的
// 是旧值，落地比 POST 的响应还晚。
let flyLogoSaving = false;
let flyLogoSavedAt = 0;
const FLY_LOGO_GRACE = 6000;
// 换台预热开关：同样勾一下就自己存，避免主轮询用旧值把勾抹掉
let warmNextSaving = false;
let warmNextSavedAt = 0;
const WARM_NEXT_GRACE = 6000;
// 最近一次 /api/status 原文：模块卡片渲染「更新中…」要读 update_module。
let lastStatus = null;
// 面板「更新此源」的前端观察器：轮询更新状态、显示进度与完成结果。
let moduleWatch = null;       // { name, startedAt, before, own }
let moduleWatchTimer = 0;

// 面板上展示的地址，优先级从高到低：
//   1. 手填的「对外地址」public_url —— 用户明确指定，最权威；
//   2. 服务端算出来的 base —— 服务端会识别 X-Forwarded-Host、并记住它见过的外网
//      域名，所以即便你是用内网 IP 打开面板、外面套了反代，它也能给对外网地址；
//   3. location.origin —— 什么都没配时的兜底（就是你现在打开面板用的这个地址）。
let serverBase = "";

// 设了访问密码时，每条地址都必须带那一段路径（/密码/playlist.m3u）。
// serverBase 是服务端算好的、本身就带密码；需要补的只有手填地址和 location.origin。
function withSecret(url) {
  const secret = String(settings.secret || "").replace(/^\/+|\/+$/g, "");
  if (!url || !secret) return url;
  const tail = "/" + encodeURIComponent(secret);
  return url.endsWith(tail) || url.endsWith("/" + secret) ? url : url + tail;
}

// 面板可能挂在 /密码/ 这种子路径下，写死 /live/xxx 会掉到根目录被密码拦住，
// 所以一律按当前文档地址解析成绝对地址。
function absUrl(path) {
  return new URL(path, document.baseURI).href;
}

function base() {
  const manual = withSecret(String(settings.public_url || "").replace(/\/+$/, ""));
  if (manual) return manual;
  if (serverBase) return serverBase.replace(/\/+$/, "");
  return withSecret(location.origin.replace(/\/+$/, ""));
}

function esc(text) {
  return String(text == null ? "" : text)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

// 模块频道清单按分类分组展示。固定顺序在前，后端新加的类别追加在后，
// 各模块（含少儿）共用一套排序，避免某个模块的分类漏显示。
const CAT_ORDER = ["央视", "卫视", "官方少儿", "动画轮播", "其它"];
function catNames(channels) {
  const map = channels && typeof channels === "object" ? channels : {};
  return Object.keys(map)
    .filter((c) => Array.isArray(map[c]) && map[c].length)
    .sort((a, b) => {
      const ia = CAT_ORDER.indexOf(a);
      const ib = CAT_ORDER.indexOf(b);
      return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib);
    });
}

function fillUrls() {
  // 订阅地址已并入「源数据与订阅地址」页右侧常驻栏，这里只填那一组输入框
  const map = {
    subUrlM3u: "/playlist.m3u",
    subUrlTxt: "/txt",
    subUrlEpg: "/epg.xml",
    subUrlJson: "/json",
  };
  for (const [id, path] of Object.entries(map)) {
    const el = $(id);
    if (!el) continue;
    // 值没变就别赋值：每 5 秒刷一次状态，赋值会把用户正在选中的文字清掉
    const next = base() + path;
    if (el.value !== next) el.value = next;
  }
}

function setDot(state) {
  const dot = $("statusDot");
  dot.className = "dot " + state;
}

// ---------------- 分区切换 ----------------
// 一页一个分区：状态 / 我的频道 / 源数据与订阅地址 / 宽带与省份 / 运行设置 / 运行日志。
// 原来的「订阅地址」单独页已合并进「源数据与订阅地址」页，不再是一个分区。
// 状态卡在 .statbar 里，不参与切换，所以切到哪个分区都还看得见。
// 新加分区必须同步登记到这里，否则 setView 会把名字当无效值退回状态页。
const VIEWS = ["status", "channels", "modules", "region", "settings", "logs"];

function setView(name, syncHash = true) {
  if (!VIEWS.includes(name)) name = "status";
  document.querySelectorAll(".view").forEach((el) => {
    el.hidden = el.dataset.view !== name;
  });
  document.querySelectorAll(".nav-item").forEach((el) => {
    el.classList.toggle("is-on", el.dataset.view === name);
  });
  if (syncHash && location.hash.slice(1) !== name) {
    history.replaceState(null, "", "#" + name);
  }
  window.scrollTo(0, 0);
}

// 顶栏在窄屏会折行，高度不是固定的；吸顶偏移按真实高度算，写死会错位
function syncTopbarHeight() {
  const bar = document.querySelector(".topbar");
  if (!bar) return;
  const h = Math.round(bar.getBoundingClientRect().height);
  if (h > 0) document.documentElement.style.setProperty("--topbar-h", h + "px");
}

function epgText(epg) {
  if (!epg) return "节目单：-";
  const n = epg.channels || 0;
  if (n > 0) {
    const ago = epg.age == null ? "" : `（${epg.age} 秒前生成）`;
    return `节目单：已对上 ${n} 个频道${ago}`;
  }
  if (epg.error) return `节目单：${epg.error}`;
  return "节目单：等待生成（更新一次即可，或者直接打开 /epg.xml 触发）";
}

function renderMissing(rows) {
  const box = $("missingNote");
  if (!box) return;
  if (!rows.length) {
    box.hidden = true;
    return;
  }
  const absent = rows.filter((r) => (r.reason || "").includes("没有这个台"));
  const failed = rows.filter((r) => !(r.reason || "").includes("没有这个台"));
  const parts = [];
  if (failed.length) {
    parts.push(`本轮没取到 ${failed.length} 个：${failed.map((r) => r.name).join("、")}`);
  }
  if (absent.length) {
    parts.push(`上游没有 ${absent.length} 个：${absent.map((r) => r.name).join("、")}`);
  }
  box.hidden = false;
  box.textContent =
    "频道缺口 — " + parts.join("；") +
    (absent.length ? "。上游没有的台不用管，模板里已注释掉；想加就自己接一个订阅源。" : "。下一轮会自动重试，已取到过的台不会从列表里消失。");
}

// 这条宽带是哪里的。识别不出来就整行不显示 —— 少一行字，比显示「未知」更不烦人。
// 只做提示：检测结果不参与采集，也不会替你去网上找本省的源（各省地址形态不同，
// 猜错的代价是整批超时）。真有本地运营商 IPTV 的，按这句提示自己加一条源即可。
function renderRegion(r) {
  const box = $("regionNote");
  if (!box) return;
  if (!r || !r.ok) {
    box.hidden = true;
    return;
  }
  const where = [r.province_name, r.isp_name].filter(Boolean).join(" · ");
  let text = `本机宽带：${where} · ${r.ipv6 ? "IPv6 可用" : "没有 IPv6 出口"}`;
  if (r.manual) text += "（手动指定）";
  if (r.province === "hubei" && r.isp === "mobile") {
    text += "。这条宽带能用自带的运营商源；频道里要是没有湖北本地台，" +
      "多半是通用版把它跳过了，换成 docker-compose.hubei.yml 即可。";
  } else if (r.province) {
    text += "。会自动按这个省份去取本省的运营商单播清单，只给央视 / 卫视补线路；" +
      "在「宽带与省份」页可以关掉，也能手动指定省份 / 运营商，跑 doctor --isp 能看这路通不通。";
    if (!r.ipv6) text += "没有 IPv6 时部分入口取不到也正常。";
  }
  box.hidden = false;
  box.textContent = text;
}

// 时刻行（「时 : 分」两个输入框，可加多行）：央视频独立更新 / 抽测时刻共用。
// 后端存 "HH:MM" 字符串数组；列表为空时给一行空行让用户直接填。
function timeRowHtml(h, m) {
  return `<div class="time-row">`
    + `<input class="time-h" type="text" inputmode="numeric" maxlength="2" placeholder="03" aria-label="时" value="${h == null ? "" : h}">`
    + `<span class="time-colon">:</span>`
    + `<input class="time-m" type="text" inputmode="numeric" maxlength="2" placeholder="00" aria-label="分" value="${m == null ? "" : m}">`
    + `<button type="button" class="time-del" title="删除这个时刻" aria-label="删除">×</button>`
    + `</div>`;
}

function renderTimeRows(id, times) {
  const box = $(id);
  if (!box) return;
  const list = (Array.isArray(times) ? times : []).map((t) => String(t).split(":"));
  if (!list.length) list.push(["", ""]);
  box.innerHTML = list.map(([h, m]) => timeRowHtml(h, m)).join("");
}

// 收集成后端要的 "HH:MM" 数组：整行空着或填得不合法（不是数字/越界）的行忽略
function timeRowsValues(id) {
  const box = $(id);
  if (!box) return [];
  const out = [];
  box.querySelectorAll(".time-row").forEach((row) => {
    const hTxt = (row.querySelector(".time-h") || {}).value || "";
    const mTxt = (row.querySelector(".time-m") || {}).value || "";
    const h = hTxt.trim();
    const m = mTxt.trim();
    if (!h && !m) return;
    if (!/^\d{1,2}$/.test(h)) return;
    if (m && !/^\d{1,2}$/.test(m)) return;
    const hh = Number(h);
    const mm = m ? Number(m) : 0;
    if (hh > 23 || mm > 59) return;
    out.push(String(hh).padStart(2, "0") + ":" + String(mm).padStart(2, "0"));
  });
  return Array.from(new Set(out)).sort();
}

function fmtTimes(arr) {
  return (Array.isArray(arr) ? arr : []).join("、");
}

// 状态页的键值表：把「顶栏四张卡」没覆盖到的信息补齐（宽带识别、开关、模式、间隔）
function fillOverview(d) {
  const rep = d.report || {};
  const reg = d.region || {};
  const s = d.settings || {};
  const put = (id, text) => {
    const el = $(id);
    if (el) el.textContent = text;
  };

  put("ovVersion", "v" + (d.version || "-"));

  if (reg.ok) {
    let where = [reg.province_name, reg.isp_name].filter(Boolean).join(" · ") || "已识别";
    if (reg.manual) where += "（手动指定）";
    where += reg.ipv6 ? " · IPv6 可用" : " · 无 IPv6 出口";
    put("ovRegion", where);
  } else {
    put("ovRegion", "未识别（不影响播放，只是不会自动按省补线路）");
  }

  put("ovAutoRegion", s.auto_region === false ? "关闭" : "开启");
  put("ovPlayMode", s.play_mode === "proxy" ? "经本机转发" : "直连 CDN");
  // 三台同看时用来判断「是不是同一条流」：一条流约 15 次/分，
  // 三台同看一条流也应该是十几；到四五十就是三路各自在拉。
  const rl = d.relay || {};
  if (rl.active_streams != null) {
    put("ovRelayLoad", `${rl.active_streams} 条流 · ${rl.up_per_min || 0} 次/分`);
  } else {
    put("ovRelayLoad", "-");
  }

  const iv = Number(s.interval_hours);
  put("ovInterval", !iv ? "关闭（只手动更新）" : iv + " 小时");
  put(
    "ovSched",
    `央视频 ${fmtTimes(s.ysp_times) || "跟随全量"} · 抽测 ${fmtTimes(s.measure_times) || "关闭"}`
  );

  const st = d.stats || {};
  const hiddenCount = (s.hidden || []).length;
  const shown = st.channels != null
    ? st.channels
    : (rep.channels_matched != null ? Math.max(rep.channels_matched - hiddenCount, 0) : null);
  const streamCount = st.streams != null ? st.streams : rep.published;
  put("ovCounts", `${shown == null ? "-" : shown} / ${streamCount == null ? "-" : streamCount}`
    + (hiddenCount ? `（另有 ${hiddenCount} 个已隐藏）` : ""));

  put("ovTime", d.generated_at ? shortTime(d.generated_at) : "-");
  put("ovRunning", d.running ? "正在更新…" : (d.last_error ? "上次更新失败" : "空闲"));
  const runningEl = $("ovRunning");
  if (runningEl) runningEl.title = d.last_error || "";
}

// 分模块台账（report.modules）：每个模块从采集到产出频道各掉了多少、为什么掉。
// 卡片上显示一行摘要，完整分类原因放在 title 里。
function ledgerText(led) {
  if (!led || typeof led !== "object") return "";
  const parts = [`采集 ${Number(led.collected) || 0}`];
  if (Number(led.duplicates) > 0) parts.push(`去重后 ${Number(led.deduped) || 0}`);
  parts.push(`探测 ${Number(led.probed) || 0}（通 ${Number(led.probe_ok) || 0}）`);
  parts.push(`可用 ${Number(led.alive) || 0}`);
  parts.push(`${Number(led.channels) || 0} 个频道`);
  let txt = `上次运行：${parts.join(" → ")}`;
  const reasons = [];
  const dp = led.dropped_probe || {};
  const df = led.dropped_filter || {};
  Object.keys(dp).sort((a, b) => dp[b] - dp[a]).slice(0, 3).forEach((k) => reasons.push(`${k} ${dp[k]}`));
  Object.keys(df).sort((a, b) => df[b] - df[a]).slice(0, 2).forEach((k) => reasons.push(`${k} ${df[k]}`));
  if (reasons.length) txt += `｜未进列表：${reasons.join("、")}`;
  if (Array.isArray(led.errors) && led.errors.length) txt += `｜错误：${led.errors[0]}`;
  return txt;
}

function ledgerShort(led) {
  if (!led || typeof led !== "object") return "";
  return `采集 ${Number(led.collected) || 0} → 可用 ${Number(led.alive) || 0} · ${Number(led.channels) || 0} 台`;
}

// 运行日志按模块渲染：每个模块各自保留最近 80 条，互不挤压。
function renderLogBox(d) {
  const box = $("log");
  if (!box) return;
  const sec = d && d.log_sections;
  const names = Array.isArray(d && d.log_modules) ? d.log_modules : [];
  const sel = $("logFilter");
  if (sel && names.length) {
    const cur = sel.value || "all";
    const opts = [`<option value="all">全部</option>`, `<option value="global">公共步骤</option>`]
      .concat(names.map((n) => `<option value="${esc(n)}">${esc(n)}</option>`));
    sel.innerHTML = opts.join("");
    sel.value = Array.from(sel.options).some((o) => o.value === cur) ? cur : "all";
  }
  let lines;
  if (!sec) {
    lines = (d && d.logs) || [];
  } else {
    const pick = sel ? sel.value : "all";
    const mods = sec.modules || {};
    if (pick === "all") lines = sec.all || d.logs || [];
    else if (pick === "global") lines = sec.global || [];
    else lines = mods[pick] || [];
  }
  const joined = (lines || []).join("\n");
  box.textContent = joined || (sel && sel.value !== "all" ? "这个模块最近没有日志" : "暂无日志");
  box.scrollTop = box.scrollHeight;
}

async function loadStatus() {
  try {
    const r = await fetch("api/status", { cache: "no-store" });
    const d = await r.json();
    lastStatus = d;
    $("version").textContent = "v" + (d.version || "-");
    const rep = d.report || {};

    settings = d.settings || {};
    // 服务端算出的 base 是「针对这次请求」的：内网直连访问就返回内网地址，
    // 经反代访问就返回外网域名。每次都无条件用它刷新，才能做到「内网看内网、
    // 外网看外网」——两个地方同时用，各自拿到各自能直接播的订阅地址。
    if (d.base) {
      serverBase = d.base;
    }
    fillUrls();

    setDot(d.running ? "busy" : (d.last_error ? "err" : "ok"));
    $("btnUpdate").disabled = !!d.running;
    $("btnUpdate").textContent = d.running ? "更新中…" : "立即更新源";

    const hidden = settings.hidden || [];
    // 顶部统计优先用服务端按当前启用模块 / 隐藏现算的 stats，关掉一个源马上
    // 跟着变，不用等下一轮生成；旧版服务没这个字段时退回上一轮报告。
    const st = d.stats || {};
    if ($("statChannels")) {
      const total = st.channels != null
        ? st.channels
        : (rep.channels_matched != null ? Math.max(rep.channels_matched - hidden.length, 0) : null);
      $("statChannels").textContent = total == null ? "-" : `${total}`;
      $("statChannels").title = st.channels != null
        ? `按当前启用的源实时统计${hidden.length ? `，已隐藏 ${hidden.length} 个` : ""}`
        : (hidden.length ? `${rep.channels_matched} 个频道，其中 ${hidden.length} 个已隐藏` : "");
    }
    $("statStreams").textContent = st.streams != null
      ? st.streams
      : (rep.published != null ? rep.published : "-");
    if (st.grades && $("statGrades")) {
      $("statGrades").textContent = gradeText(st.grades) || "-";
    }
    // 卡片窄，完整的 ISO 时间会把格子撑破（手机上直接横向溢出），只留到分钟
    $("statTime").textContent = shortTime(d.generated_at);
    $("statTime").title = d.generated_at || "";

    const relay = d.relay || {};
    const banner = $("relayBanner");
    if (banner) {
      const blocked = relay.blocked_for || 0;
      // 这几个计数是「自容器启动以来」的累计值，不会清零。只有最近 60 秒内
      // 还在失败（或正在限流）才算「现在有问题」，用黄色警示；更早的失败
      // 降成灰色信息条，否则白天限流一次，黄条会一直挂到下次重启吓人。
      const failAgo = relay.last_failure_ago;
      const dnsAgo = relay.last_dns_failure_ago;
      const failRecent = failAgo != null && failAgo <= 60;
      const dnsRecent = dnsAgo != null && dnsAgo <= 60;
      const lastMsg = relay.last_failure || (relay.errors && relay.errors[0]) || "";
      const dnsMsg = relay.last_dns_failure || (relay.dns_errors && relay.dns_errors[0]) || "";
      const showBanner = (text, warning) => {
        banner.hidden = false;
        banner.className = warning ? "banner" : "banner quiet";
        banner.textContent = text;
      };
      const agoText = (sec) => {
        if (sec == null) return "时间未知";
        if (sec < 5) return "刚刚";
        if (sec < 60) return `${Math.round(sec)} 秒前`;
        if (sec < 3600) return `${Math.round(sec / 60)} 分钟前`;
        if (sec < 86400) return `${Math.round(sec / 3600)} 小时前`;
        return `${Math.round(sec / 86400)} 天前`;
      };
      if (blocked > 0) {
        // 央视频按族冷却（服务端 family_waits 给出两族各剩多少秒）：
        // 说清是 IPv4、IPv6 还是两条出口都在限流，别只丢一句「按 IP 限流」。
        const waits = relay.family_waits || {};
        const v4 = waits.ipv4 || 0;
        const v6 = waits.ipv6 || 0;
        const mins = (sec) => Math.max(1, Math.ceil(sec / 60));
        let head;
        if (v4 > 0 && v6 > 0) {
          head = `IPv4 与 IPv6 双出口限流中（两族都在冷却），分别约 ${mins(v4)} 分钟、${mins(v6)} 分钟后自动重试`;
        } else if (v4 > 0) {
          head = `IPv4 出口限流中（IPv6 未受限），约 ${mins(v4)} 分钟后自动重试`;
        } else if (v6 > 0) {
          head = `IPv6 出口限流中（IPv4 未受限），约 ${mins(v6)} 分钟后自动重试`;
        } else {
          head = `上游正在按 IP 限流（尚未区分到具体地址族），约 ${blocked} 秒内会放慢去要新地址的节奏（避免越要越死）`;
        }
        showBanner(
          `${head}。正在播的台会用上一份清单顶住，卡一下会自动接回来；这时候连着切台更容易卡。`,
          true,
        );
      } else if (failRecent) {
        // 这三类失败的成因完全不一样，以前一律写成「上游拒绝过 N 次」，还会把
        // 最近一次的原始文案直接塞进括号里（比如「上游返回 200」）——看起来
        // 像「拒绝了 17 次，返回的却是 200」，自相矛盾。按成因分别说话。
        const latest = lastMsg;
        const throttled = /40[13]\b|417/.test(latest);
        const blank = /空内容/.test(latest);
        const offline = /返回 0/.test(latest);
        const why = throttled
          ? "这类是上游明确拒了，基本是出口速率超了——把「清单刷新」调到 8~10 秒、别连着切台，比换播放方式管用。"
          : blank
            ? "空清单是节点刚切换或回源没拿到内容，再要一次通常就有；连着出现才需要换票。"
            : offline
              ? "连不上是本机到这个节点没建起连接（不是限流），会自动换入口、换票，几秒内恢复。"
              : "正在用上一份清单续供，卡一下会自己接回来。";
        // 解析失败不占 failures（那是本机的事），但两类同时出现时也不能被
        // 上面那句盖住——三种原因要修的地方完全不同。
        const dnsHint = relay.dns_failures > 0
          ? ` 另有 ${relay.dns_failures} 次本机域名解析失败（请求没发出去），先把 NAS 宿主机的 DNS 换成 223.5.5.5。`
          : "";
        // 「发了略旧的清单」是每一轮刷新迟到都会做的正常动作，不是失败次数，
        // 不能写成「其中 N 次」——那会让人以为 N 是 failures 的子集（出现过 43 > 17）。
        const staleHint = relay.stale_served > 0
          ? `另外有 ${relay.stale_served} 次先发了略旧的清单顶着（正常节奏，不计入失败）。`
          : "";
        showBanner(
          `最近还在取清单失败（累计 ${relay.failures} 次，最近一次在 ${agoText(failAgo)}` +
          `${latest ? `，原因「${latest}」` : ""}）。` + why + staleHint + dnsHint,
          true,
        );
      } else if (dnsRecent) {
        // 本机解析失败和上游拒绝是两件事：请求一个字节都没发出去，
        // 等解封、换 IP 都没有用，该查的是 NAS 自己的 DNS。
        showBanner(
          `本机域名解析异常（累计 ${relay.dns_failures} 次，最近一次在 ${agoText(dnsAgo)}` +
          `${dnsMsg ? `，${dnsMsg}` : ""}）——这不是上游限流，请求还没发出去。` +
          "通常是 NAS 的 DNS 或路由器解析抽风，15 秒内会自动重试；一直这样就把 NAS 宿主机的 DNS 换成 223.5.5.5 或 119.29.29.29。",
          true,
        );
      } else if (relay.failures > 0 || relay.dns_failures > 0) {
        const parts = [];
        if (relay.failures > 0) {
          parts.push(
            `上游取清单失败 ${relay.failures} 次（最近一次在 ${agoText(failAgo)}` +
            `${lastMsg ? `：${lastMsg}` : ""}）`,
          );
        }
        if (relay.dns_failures > 0) {
          parts.push(`本机域名解析异常 ${relay.dns_failures} 次（最近一次在 ${agoText(dnsAgo)}）`);
        }
        const staleHint = relay.stale_served > 0
          ? `另有 ${relay.stale_served} 次用略旧的清单顶住（正常节奏，不计入失败）。`
          : "";
        showBanner(
          `已恢复，当前没有在限流。历史累计（自本次启动）：${parts.join("；")}。` + staleHint,
          false,
        );
      } else {
        banner.hidden = true;
      }
    }

    renderMissing(rep.missing || []);
    renderRegion(d.region || {});
    fillOverview(d);

    const epgNoteText = epgText(d.epg);
    if ($("subEpgNote")) $("subEpgNote").textContent = epgNoteText;
    fillRemoteLogoNote(d.settings || {}, d.remote_logos || {});
    fillSettings(d.settings || {});

    renderLogBox(d);
  } catch (e) {
    setDot("err");
    $("log").textContent = "无法连接服务：" + e;
  }
}

// 自定义源卡片节点。模块网格每次轮询都整块重建，卡片会被摘出 DOM，按 id 也查不到了，
// 所以这里常驻一份引用：重建后靠它把卡片（连同表单里没提交的内容和已绑事件）放回去。
let customCardEl = null;

// 飞牛台标预热进度。开关打开后服务端要逐个台验证「这条公网直链真有图」，
// 4 并发跑完两三百个台大约两分钟。不显示进度的话，用户会以为开关没生效。
function fillRemoteLogoNote(s, st) {
  // 以勾选框为准：用户刚勾上、保存还在路上时，服务端返回的还是旧值，
  // 按旧值折叠会让说明「闪一下就没了」。
  const on = $("setFlyLogo") ? $("setFlyLogo").checked : s.fly_logo === true;
  // 详细说明只在勾选后展开，否则这一栏会被六行文字撑得很高
  if ($("flyLogoDetail")) $("flyLogoDetail").hidden = !on;
  const note = $("flyLogoNote");
  if (!note) return;
  if (!on) {
    note.hidden = true;
    return;
  }
  const ready = Number(st.ready || 0);
  const pending = Number(st.pending || 0);
  const empty = Number(st.empty || 0);
  note.hidden = false;
  if (st.busy || pending > 0) {
    note.className = "hint";
    note.textContent =
      `正在为飞牛准备台标：已有 ${ready} 个台可用，还有 ${pending} 个在验证。`
      + "验证完刷新一次即可全部生效，不用改配置。";
    return;
  }
  if (!ready && !empty) {
    note.className = "hint";
    note.textContent = "还没有开始准备：打开开关后会自动开始，也可以直接拉一次订阅触发。";
    return;
  }
  note.className = "hint ok";
  const short = empty ? `，${empty} 个台（多为地方台）没有公网图，会自动回退本机地址` : "";
  note.textContent = `台标已就绪：${ready} 个台有公网直链${short}。`;
}

// ---- 模块卡片拖拽排序 ----
// 顺序存 panel.json 的 module_order（数组，模块名）；自定义源卡片和「更多源」不参与，固定收尾。
// 拖动只改面板展示顺序（以及自选订阅里的勾选清单），不影响采集和订阅输出。
let moduleDragCtx = null;

// 网格里当前卡片的顺序（只算带 data-module 的固定模块卡，不含自定义源）
function moduleCardsInOrder(box) {
  if (!box) return [];
  return Array.from(box.querySelectorAll(":scope > .builtin-module[data-module]"))
    .map((el) => String(el.dataset.module || ""))
    .filter(Boolean);
}

// 按给定顺序重排卡片：逐个 appendChild，已存在的节点只是挪位置，不重建
function arrangeModuleCards(box, order) {
  if (!box || !Array.isArray(order)) return;
  order.forEach((name) => {
    const card = box.querySelector(`:scope > .builtin-module[data-module="${CSS.escape(String(name))}"]`);
    if (card) box.appendChild(card);
  });
}

function setModuleOrderNote(text, kind = "") {
  const el = $("moduleOrderNote");
  if (!el) return;
  el.hidden = !text;
  el.className = `hint result${kind ? " " + kind : ""}`;
  el.textContent = text || "";
}

async function saveModuleOrder(order, okText) {
  try {
    const r = await fetch("api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ module_order: order }),
    });
    const d = await r.json();
    if (d.error) throw new Error(d.error);
    settings = d.settings || settings;
    setModuleOrderNote(okText || "顺序已保存，刷新页面也保持这个顺序。", "ok");
    return true;
  } catch (err) {
    setModuleOrderNote(`顺序保存失败：${(err && err.message) || err}；已恢复为上次保存的顺序。`, "err");
    if (settings) fillSettings(settings);
    return false;
  }
}

function bindModuleDrag(box) {
  if (!box) return;
  box.addEventListener("pointerdown", (e) => {
    const handle = e.target.closest(".builtin-drag");
    if (!handle || e.button > 0 || moduleDragging) return;
    const card = handle.closest(".builtin-module[data-module]");
    if (!card || card.parentElement !== box) return;
    e.preventDefault();
    moduleDragging = true;
    moduleDragCtx = {
      card,
      box,
      pointerId: e.pointerId,
      startOrder: moduleCardsInOrder(box),
    };
    card.classList.add("is-dragging");
    box.classList.add("is-sorting");
    try { handle.setPointerCapture(e.pointerId); } catch (_) { /* 老浏览器忽略 */ }
    setModuleOrderNote("");
  });
  box.addEventListener("pointermove", (e) => {
    const ctx = moduleDragCtx;
    if (!ctx || e.pointerId !== ctx.pointerId) return;
    e.preventDefault();
    const { card, box: grid } = ctx;
    const x = e.clientX;
    const y = e.clientY;
    const others = Array.from(grid.querySelectorAll(":scope > .builtin-module[data-module]"))
      .filter((c) => c !== card);
    if (!others.length) return;
    // 找离指针最近的那张卡（两列网格里直接按距离比，横向纵向都管用）
    let target = null;
    let best = Infinity;
    for (const c of others) {
      const r = c.getBoundingClientRect();
      const dx = x < r.left ? r.left - x : (x > r.right ? x - r.right : 0);
      const dy = y < r.top ? r.top - y : (y > r.bottom ? y - r.bottom : 0);
      const dist = dx * dx + dy * dy;
      if (dist < best) { best = dist; target = c; }
    }
    if (!target) return;
    const r = target.getBoundingClientRect();
    const sameRow = y >= r.top && y <= r.bottom;
    // 同一行里按左右半边决定插前还是插后；跨行按上下半边
    const before = sameRow ? x < r.left + r.width / 2 : y < r.top + r.height / 2;
    if (before) grid.insertBefore(card, target);
    else grid.insertBefore(card, target.nextSibling);
  });
  const endDrag = async (e) => {
    const ctx = moduleDragCtx;
    if (!ctx) return;
    if (e && e.pointerId !== undefined && e.pointerId !== ctx.pointerId) return;
    moduleDragCtx = null;
    moduleDragging = false;
    const { card, box: grid, startOrder } = ctx;
    card.classList.remove("is-dragging");
    grid.classList.remove("is-sorting");
    const order = moduleCardsInOrder(grid);
    // 只是点了一下把手没挪位置：不提交、不提示
    if (order.join("|") === startOrder.join("|")) return;
    setModuleOrderNote("正在保存顺序…");
    await saveModuleOrder(order);
  };
  box.addEventListener("pointerup", endDrag);
  box.addEventListener("pointercancel", endDrag);
}

function fillSettings(s) {
  if (settingsDirty) return;
  if ($("setPlayMode")) $("setPlayMode").value = s.play_mode || "direct";
  if ($("setAutoRegion")) $("setAutoRegion").value = s.auto_region === false ? "0" : "1";
  if ($("setRegion")) $("setRegion").value = s.region || "";
  if ($("setIsp")) $("setIsp").value = s.isp || "";
  if ($("setAutoSwitch")) $("setAutoSwitch").value = s.auto_switch === false ? "0" : "1";
  // 缺省视为开：缺这个字段的老部署按推荐值勾上
  if ($("setYspRelay")) $("setYspRelay").checked = s.ysp_relay !== false;
  if ($("setYspPlain")) $("setYspPlain").checked = s.ysp_plain !== false;
  if ($("setPesEnabled")) $("setPesEnabled").checked = s.pes_enabled === true;
  if ($("setPublicUrl")) $("setPublicUrl").value = s.public_url || "";
  // 台标基地址：留空 = 跟对外地址走。飞牛影视需要填公网 https 域名。
  if ($("setLogoBase")) $("setLogoBase").value = s.logo_base || "";
  // 飞牛影视台标开关：开了之后订阅里的 tvg-logo 换成公网直链，局域网也能显示
  // 它自己会上保存，往返途中与刚存完的几秒内都别按服务端旧值把勾抹掉。
  if ($("setFlyLogo") && !flyLogoSaving && Date.now() - flyLogoSavedAt > FLY_LOGO_GRACE) {
    $("setFlyLogo").checked = s.fly_logo === true;
  }
  // 换台预热开关：勾选/取消即时保存。往返途中与刚存完的几秒内不按服务端旧值覆盖
  if ($("setWarmNext") && !warmNextSaving && Date.now() - warmNextSavedAt > WARM_NEXT_GRACE) {
    $("setWarmNext").checked = s.warm_next === true;
    if ($("warmNextDetail")) $("warmNextDetail").hidden = !$("setWarmNext").checked;
  }
  if ($("setInterval")) $("setInterval").value = s.interval_hours != null ? s.interval_hours : "";
  renderTimeRows("yspTimes", s.ysp_times);
  renderTimeRows("measureTimes", s.measure_times);
  if ($("setTtl")) $("setTtl").value = s.playlist_ttl != null ? s.playlist_ttl : "";
  if ($("setCache")) $("setCache").value = s.cache_mb != null ? s.cache_mb : "";
  if ($("setEpgSource")) $("setEpgSource").value = s.epg_source || "";
  if ($("setSecret")) $("setSecret").value = s.secret || "";
  if ($("setMiguEnabled")) $("setMiguEnabled").value = s.migu_enabled === false ? "0" : "1";
  if ($("setMiguUser")) $("setMiguUser").value = s.migu_user_id || "";
  // 令牌不回传：框里始终留空，留空 = 不修改
  if ($("setMiguToken")) $("setMiguToken").value = "";
  if ($("setMiguRate")) $("setMiguRate").value = String(s.migu_rate || 3);
  if ($("setMiguH265")) $("setMiguH265").checked = s.migu_h265 !== false;
  if ($("setMiguEdgeDispatch")) $("setMiguEdgeDispatch").checked = s.migu_edge_dispatch !== false;
  if ($("setMiguDispatch")) $("setMiguDispatch").checked = s.migu_client_dispatch !== false;
  if ($("setMiguRefresh")) $("setMiguRefresh").value = s.migu_refresh != null ? s.migu_refresh : 360;
  if ($("miguStatus") && s.migu_account_set !== undefined) {
    $("miguStatus").hidden = false;
    $("miguStatus").textContent = s.migu_account_set
      ? "已绑定咪咕账号：换票会按账号权益给画质。令牌不再显示，留空表示不修改。"
      : "当前为游客模式：最高标清 540P。要提画质请在上面填账号 ID 和令牌。";
  }
  // 源数据模块：四个内置大类置顶（点开看说明/配置），其余源收进「更多源」。
  // 清单由后端从 sources.toml + 注入源实时生成，前端不写死模块名字。
  const catalog = s.modules || {};
  const builtins = Array.isArray(catalog.builtins) ? catalog.builtins : [];
  const others = Array.isArray(catalog.others) ? catalog.others : [];
  if ($("builtinModules") && !moduleDragging) {
    const stNow = lastStatus || {};
    const runningNow = !!stNow.running;
    const busyModule = runningNow ? String(stNow.update_module || "") : "";
    $("builtinModules").innerHTML = builtins.map((m) => {
      const name = String(m.name || "");
      const members = Array.isArray(m.members) ? m.members : [];
      const types = Array.isArray(m.types) ? m.types : [];
      const channels = m.channels && typeof m.channels === "object" ? m.channels : {};
      const count = Number(m.count) || 0;
      const collected = Number(m.collected) || 0;
      const available = m.available !== false;
      const skipReason = String(m.skip_reason || "");
      const isLocal = name === "本省官方源";
      const local = (isLocal && m.local && typeof m.local === "object") ? m.local : null;
      const statusCls = (available && m.enabled) ? "on" : "off";
      const busy = busyModule === name;
      // count = 当前列表里真有的频道；collected = 历史采集条数。
      // 开着却一条都没进列表时，别拿历史数字冒充"抓到 N 个"，要明确催一次更新。
      let statusTxt;
      if (busy) {
        statusTxt = "◌ 正在更新这个源…（采集与探测需要一会儿，完成后自动刷新）";
      } else if (!available) {
        statusTxt = `○ ${skipReason || "当前宽带上不可用，已自动跳过"}`;
      } else if (isLocal) {
        // 本省官方源：按保存的省份 + 运营商去公开库拉清单，状态直接说能不能拉到
        if (!m.enabled) {
          statusTxt = (local && local.state === "default_off")
            ? `○ ${local.reason || "默认关闭：湖北移动已内置运营商源，本省这份与内置台重复"}`
            : `○ 已关闭${local && local.reason ? " · " + local.reason : ""}`;
        } else if (local && local.state === "ok") {
          statusTxt = `● 正常 · 已接入 ${local.entries} 条线路，覆盖 ${local.channels_total} 个台`
            + (local.updated_at ? ` · 拉取于 ${local.updated_at}` : "");
        } else if (local && local.state === "stale") {
          statusTxt = `◐ 沿用上次缓存（${local.entries} 条 / ${local.channels_total} 个台，${local.updated_at || "较早"}）`
            + (local.reason ? ` · ${local.reason}` : "");
        } else if (local && local.state === "unknown") {
          statusTxt = `○ ${local.reason || "还没识别出本机宽带"}`;
        } else {
          statusTxt = `○ 还没拉到可接入的清单${local && local.reason ? " · " + local.reason : ""}`;
        }
      } else if (!m.enabled) {
        statusTxt = `○ 已关闭 · 上次抓到 ${collected || count} 个频道`;
      } else if (count > 0) {
        statusTxt = `● 正常 · 抓到 ${count} 个频道`;
      } else if (collected > 0) {
        statusTxt = `● 已开启 · 上次抓到 ${collected} 条 · 尚未进入列表，点「更新此源」`;
      } else {
        statusTxt = "● 已开启 · 还没抓到频道，点「更新此源」";
      }
      // 分类频道名标签：央视 / 卫视 / 其它，每类显示前若干个名
      const cats = catNames(channels);
      const chips = cats.map((c) => {
        const names = channels[c];
        const preview = names.slice(0, 4).map(esc).join("、");
        const more = names.length > 4 ? ` 等 ${names.length} 个` : `（${names.length}）`;
        return `<span class="builtin-chip" title="${esc(names.join("、"))}">${esc(c)} ${esc(preview)}${esc(more)}</span>`;
      }).join("");
      const localChips = (isLocal && local && Array.isArray(local.channels) && local.channels.length)
        ? `<div class="builtin-chips"><span class="builtin-chip" title="${esc(local.channels.join("、"))}">可接入 ${esc(local.channels.slice(0, 6).join("、"))}${local.channels.length > 6 ? ` 等 ${local.channels.length} 个` : `（${local.channels.length}）`}</span></div>`
        : "";
      let detail;
      if (isLocal) {
        detail = "按「宽带与省份」保存的省份 + 运营商，去公开清单库拉取本省运营商的单播清单；只收模板内的央视 / 卫视。湖北移动已内置运营商源，本省这份与内置台重复，默认关闭，需要时可手动打开。";
      } else if (name === "湖北移动源") {
        detail = "项目内置的湖北移动清单，仅湖北移动宽带可用；其它省份 / 运营商自动跳过，不再白跑。";
      } else if (name === "第三方聚合源") {
        detail = "官方直连与多条公开聚合线路合并管理；对聚合源放宽画质 / 速率门槛，优先凑齐央视 + 卫视（低速线路排后面当备用），扫到的其它频道符合条件也保留；同一台多线路一起探测、去重、择优。";
      } else {
        detail = members.length
          ? `包含底层源：${members.map(esc).join("、")}`
          : "当前配置里没有这一组的底层源，打开后下一轮才会采集。";
      }
      // 关闭的模块不给「更新此源」：开关关着时订阅也会把它过滤掉，更新了看不到。
      // 更新进行中时按钮保持禁用并写「更新中…」，等 5 秒轮询重绘也不会被还原成可点。
      let updateBtn;
      if (!available) {
        updateBtn = `<button type="button" class="builtin-update" disabled title="${esc(skipReason || "当前宽带上不可用")}">更新此源</button>`;
      } else if (!m.enabled) {
        updateBtn = `<button type="button" class="builtin-update" disabled title="先打开开关再更新">更新此源</button>`;
      } else if (busy) {
        updateBtn = `<button type="button" class="builtin-update is-busy" disabled>更新中…</button>`;
      } else if (runningNow) {
        updateBtn = `<button type="button" class="builtin-update" disabled title="正在更新别的源，等它完成后再试">更新此源</button>`;
      } else {
        updateBtn = `<button type="button" class="builtin-update" data-update="${esc(name)}">更新此源</button>`;
      }
      const ledTxt = ledgerText(m.ledger);
      const inMain = m.in_main !== false;
      return `<div class="builtin-module${busy ? " is-updating" : ""}${available ? "" : " is-unavailable"}" data-module="${esc(name)}"${available ? "" : ' data-unavailable="1"'}>`
        + `<div class="builtin-head">`
        + `<label class="builtin-toggle">`
        + `<input type="checkbox" class="module-switch"${m.enabled ? " checked" : ""}${available ? "" : " disabled"}>`
        + `</label>`
        + `<button type="button" class="builtin-name">${esc(name)}</button>`
        + `<span class="module-type">${types.map(esc).join(" / ")}</span>`
        + `<button type="button" class="builtin-drag" title="按住拖动调整模块顺序" aria-label="拖动调整「${esc(name)}」的顺序">⠿</button>`
        + `</div>`
        + `<p class="builtin-status ${busy ? "busy" : statusCls}">${esc(statusTxt)}</p>`
        + (ledTxt ? `<p class="hint builtin-ledger" title="${esc(ledTxt)}">${esc(ledTxt)}</p>` : "")
        + (chips ? `<div class="builtin-chips">${chips}</div>` : (localChips || `<p class="hint">${esc(detail)}</p>`))
        + (chips && localChips ? `<p class="hint">${esc(detail)}</p>` : "")
        + `<label class="main-sub-row" title="取消后这个模块只采集、不进主订阅，只供自选订阅按需选择；改完点上方「保存配置」生效"><input type="checkbox" class="main-switch"${inMain ? " checked" : ""}> 进主订阅<span class="hint">${inMain ? "" : "取消后只供自选订阅"}</span></label>`
        + `<div class="builtin-actions">`
        + updateBtn
        + `<button type="button" class="builtin-config-btn" data-config="${esc(name)}">配置 ›</button>`
        + `</div>`
        + `</div>`;
    }).join("");
    // 少儿频道是独立采集模块：自己抓 CCTV-14 / 咪咕少儿 / 聚合列表少儿台，
    // 不依赖其它模块开关。它走独立的 kids_enabled 开关，仍由前端单独渲染卡片；
    // 开启后内容作为「少儿频道」分组出现在上面那一条 M3U 订阅里。
    const kidsOn = s.kids_enabled !== false;
    const kidsCartoon = s.kids_cartoons !== false;
    const kids = (catalog.kids && typeof catalog.kids === "object") ? catalog.kids : {};
    const kidsCh = kids.channels && typeof kids.channels === "object" ? kids.channels : {};
    const kidsCount = Number(kids.count) || 0;
    const kidsCollected = Number(kids.collected) || 0;
    const kidsInMain = kids.in_main !== false;
    // 和各模块一样，按分类列出「抓到了哪些台」，家长一眼能看到具体频道名
    const kidCats = catNames(kidsCh);
    const kidChips = kidCats.map((c) => {
      const names = kidsCh[c];
      const preview = names.slice(0, 4).map(esc).join("、");
      const more = names.length > 4 ? ` 等 ${names.length} 个` : `（${names.length}）`;
      return `<span class="builtin-chip" title="${esc(names.join("、"))}">${esc(c)} ${esc(preview)}${esc(more)}</span>`;
    }).join("");
    let kidStatus;
    const kidsBusy = runningNow && busyModule === "少儿频道";
    if (kidsBusy) {
      kidStatus = "◌ 正在更新这个源…（采集与探测需要一会儿，完成后自动刷新）";
    } else if (!kidsOn) {
      kidStatus = `○ 已关闭 · 上次抓到 ${kidsCollected || kidsCount} 个频道`;
    } else if (kidsCount > 0) {
      kidStatus = `● 正常 · 抓到 ${kidsCount} 个频道 · `
        + (kidsInMain ? "主订阅含「少儿频道」分组" : "不进主订阅（仅供自选订阅）");
    } else if (kidsCollected > 0) {
      kidStatus = `● 已开启 · 上次抓到 ${kidsCollected} 条 · 尚未进入列表，点「更新此源」`;
    } else {
      kidStatus = "● 已开启 · 还没抓到频道，点「更新此源」";
    }
    let kidsBtn;
    if (!kidsOn) {
      kidsBtn = `<button type="button" class="builtin-update" disabled title="先打开开关再更新">更新此源</button>`;
    } else if (kidsBusy) {
      kidsBtn = `<button type="button" class="builtin-update is-busy" disabled>更新中…</button>`;
    } else if (runningNow) {
      kidsBtn = `<button type="button" class="builtin-update" disabled title="正在更新别的源，等它完成后再试">更新此源</button>`;
    } else {
      kidsBtn = `<button type="button" class="builtin-update" data-update="少儿频道">更新此源</button>`;
    }
    const kidLed = ledgerText(kids.ledger);
    const kidsHtml = (`<div class="builtin-module${kidsBusy ? " is-updating" : ""}" data-module="少儿频道">`
      + `<div class="builtin-head">`
      + `<label class="builtin-toggle"><input type="checkbox" id="kidsEnabled"${kidsOn ? " checked" : ""}></label>`
      + `<span class="builtin-name">少儿频道</span>`
      + `<span class="module-type">独立少儿源</span>`
      + `<button type="button" class="builtin-drag" title="按住拖动调整模块顺序" aria-label="拖动调整「少儿频道」的顺序">⠿</button>`
      + `</div>`
      + `<p class="builtin-status ${kidsBusy ? "busy" : (kidsOn ? "on" : "off")}">${esc(kidStatus)}</p>`
      + (kidLed ? `<p class="hint builtin-ledger" title="${esc(kidLed)}">${esc(kidLed)}</p>` : "")
      + (kidChips ? `<div class="builtin-chips">${kidChips}</div>` : "")
      + `<div class="kids-cartoon-row"${kidsOn ? "" : " hidden"}>`
      + `<label class="chk"><input type="checkbox" id="kidsCartoons"${kidsCartoon ? " checked" : ""}>`
      + `包含动画轮播（海绵宝宝等，内容由上游决定）</label></div>`
      + `<label class="main-sub-row" title="取消后少儿频道只采集、不进主订阅，只供自选订阅按需选择；改完点上方「保存配置」生效"><input type="checkbox" class="main-switch"${kidsInMain ? " checked" : ""}> 进主订阅<span class="hint">${kidsInMain ? "" : "取消后只供自选订阅"}</span></label>`
      + `<div class="builtin-actions">`
      + kidsBtn
      + `<button type="button" class="builtin-config-btn" data-config="少儿频道">配置 ›</button>`
      + `</div>`
      + `</div>`);
    // 默认顺序：少儿频道排在「咪咕视频」和「第三方聚合源」之间。
    // 插到「第三方聚合源」前面；万一以后没有这个锚点，退回放在内置卡片末尾。
    const kidsAnchor = $("builtinModules").querySelector('.builtin-module[data-module="第三方聚合源"]');
    if (kidsAnchor) kidsAnchor.insertAdjacentHTML("beforebegin", kidsHtml);
    else $("builtinModules").insertAdjacentHTML("beforeend", kidsHtml);
    // 按后端给的顺序重排卡片：保存过自定义顺序就按自定义的来，没保存过就是默认顺序
    arrangeModuleCards($("builtinModules"), catalog.order);
  }
  // 自定义源卡片排在所有内置卡片（含少儿频道）后面。它写在 index.html 里（不是字符串拼的，表单很长），
  // 这里把那个节点挪进网格容器末尾。
  //
  // **必须缓存节点引用**：模块卡片是每次轮询都整块 innerHTML 重建的，重建会把
  // 上次挪进去的卡片一起摘掉；那时再按 id 查询已经是 null，卡片就此消失。
  // 拿着引用重新 append，节点连同里面已填的表单内容和绑定的事件一起回来。
  if (!customCardEl) customCardEl = $("customSourcesBox");
  if (customCardEl && $("builtinModules")) {
    $("builtinModules").appendChild(customCardEl);
  }
  if ($("moduleList")) {
    $("moduleList").innerHTML = others.map((m) => {
      const name = String(m.name || "");
      const led = ledgerShort(m.ledger);
      const inMain = m.in_main !== false;
      return `<div class="module-row" data-module="${esc(name)}">`
        + `<label class="module-row-main"><input type="checkbox" class="module-switch"${m.enabled ? " checked" : ""}>`
        + `<span class="module-name">${esc(name)}</span></label>`
        + `<span class="module-type">${esc(String(m.type || ""))}</span>`
        + (led ? `<span class="module-ledger" title="${esc(ledgerText(m.ledger))}">${esc(led)}</span>` : "")
        + `<label class="main-sub-inline" title="取消后只采集、不进主订阅，只供自选订阅按需选择；改完点上方「保存配置」生效"><input type="checkbox" class="main-switch"${inMain ? " checked" : ""}> 进主订阅</label>`
        + "</div>";
    }).join("") || '<p class="hint">没有其它源。</p>';
  }
  // 一条「其它源」都没有时，这个折叠区点开只能看到「没有其它源」，纯噪音，直接收起。
  if ($("moreSourcesBox")) $("moreSourcesBox").hidden = others.length === 0;
  if ($("moduleStatus")) {
    $("moduleStatus").hidden = false;
    const all = builtins.concat(others);
    // 自定义源不在 others 里（它有自己的卡片、自己那张卡上写着自己的状态），
    // 但它确实占了网格里一张卡，所以总数要算上，否则加一条源这个数不动。
    const custom = catalog.custom || {};
    const customCount = Number(custom.count) || 0;
    const on = all.filter((m) => m.enabled).length
      + ($("kidsEnabled")?.checked ? 1 : 0)
      + (Number(custom.enabled) > 0 ? 1 : 0);
    const total = all.length + 1 + (customCount > 0 ? 1 : 0);
    $("moduleStatus").textContent = `共 ${total} 个模块，已启用 ${on} 个。`;
  }
  // 咪咕启用以内置卡片开关为准，回填到配置块里的下拉，两者保持同步
  const miguBuiltin = builtins.find((m) => m.name === "咪咕视频");
  if ($("setMiguEnabled") && miguBuiltin) {
    $("setMiguEnabled").value = miguBuiltin.enabled ? "1" : "0";
  }
  // 自定义源卡片的「进主订阅」勾选（卡片不随轮询重建，单独回填）
  syncCustomMainSwitches(s);
  // 自选订阅编辑区与预设列表
  renderCustomSubs();
}

// 把 panel.json 的 main_exclude 同步到自定义源卡片里的「进主订阅」勾选
function syncCustomMainSwitches(s) {
  const excluded = new Set(Array.isArray(s && s.main_exclude) ? s.main_exclude : []);
  document.querySelectorAll("#customList .module-row[data-module]").forEach((row) => {
    const sw = row.querySelector(".main-switch");
    if (sw) sw.checked = !excluded.has(row.dataset.module);
  });
}

// 模块「配置 ›」弹窗：每个模块单独看它抓到的频道和自己的配置。
// 只有咪咕有账号/画质表单（沿用现有 miguConfig 节点，不新建 id）；央视频与
// 其它模块展示说明文字。后面要给某模块加配置项，在这里按名字加一支即可。
const MODULE_INFO = {
  "咪咕视频": "央视 / 卫视 / 体育等频道，播放时现换一张有效地址。账号与画质在下面单独保存。",
  "央视频": "央视与卫视的官方公开频道，匿名取流。会员频道登录暂未内置。",
  "第三方聚合源": "官方直连与多条公开聚合线路合并管理；聚合源放宽画质/速率门槛，优先凑齐央视 + 卫视，其它频道符合条件也保留，按画质和延迟自动选最快的。没有单独账号配置。",
  "湖北移动源": "项目内置的湖北移动官方清单，仅湖北移动宽带可用；其它省份/运营商自动跳过。",
  "本省官方源": "按「宽带与省份」保存的省份 + 运营商，从公开清单库拉取本省运营商单播清单；只收模板内的央视/卫视。湖北移动已内置运营商源，本省这份默认关闭，需要时可手动打开。",
  "少儿频道": "独立采集 CCTV-14、咪咕少儿分类、聚合列表里的少儿台与动画轮播，不依赖其它模块开关。播放在下面选地址族。",
};

let currentModuleName = "";

function openModuleModal(name) {
  const modal = $("moduleModal");
  if (!modal) return;
  currentModuleName = name;
  const mods = (settings && settings.modules) || {};
  // 少儿频道不在 builtins 里，频道清单单独放在 modules.kids
  const builtin = name === "少儿频道"
    ? (mods.kids || {})
    : ((mods.builtins || []).find((m) => m.name === name) || {});
  const channels = builtin.channels || {};
  if ($("moduleModalTitle")) $("moduleModalTitle").textContent = name + " · 配置";

  // 地址族三态回填；湖北移动源的下发地址是 IPv6 边缘，隐藏「仅 IPv4」
  const modes = (settings && settings.module_ip_mode) || {};
  const mode = modes[name] || "auto";
  const v4Input = $("setIpModeV4");
  if (v4Input) v4Input.closest("label").hidden = name === "湖北移动源";
  const radios = document.querySelectorAll('input[name="ipMode"]');
  radios.forEach((el) => { el.checked = el.value === (mode === "ipv4" && name === "湖北移动源" ? "auto" : mode); });
  if ($("ipModeNote")) $("ipModeNote").hidden = true;
  // 央视频专有说明：地址族只管 NAS 取清单走哪一族，跟盒子自己的网络无关。
  // 出口 IPv4 被央视频单独限流时（实测：v4 取清单一律 403、v6 正常），
  // 选「仅 IPv4」会一直拿不到新清单，表现就是播一会儿报「源服务器返回错误」。
  if ($("ipModeExtra")) {
    const extra = name === "央视频";
    $("ipModeExtra").hidden = !extra;
    if (extra) {
      $("ipModeExtra").textContent = "这一项只决定 NAS 去央视频取清单时走哪一族，跟盒子自己的网络无关——盒子只有 IPv4 也可以选「自适应」。"
        + "实测：出口 IPv4 被央视频单独限流时（清单请求 v4 一律 403、v6 正常），选「仅 IPv4」会一直拿不到新清单，"
        + "画面播一会儿就报「源服务器返回错误」；换成「自适应」会改用 IPv6 取清单，分片仍由盒子自己直连，不受影响。";
    }
  }
  // 抓到的频道：按分类列频道名
  const box = $("moduleChannels");
  if (box) {
    const cats = catNames(channels);
    const total = Number(builtin.count) || 0;
    const collected = Number(builtin.collected) || 0;
    if (!cats.length) {
      // 列表里没有台时，历史采集数只做说明，不能让人以为这些台现在能播
      const hint = collected > 0
        ? `上次采集到 ${collected} 条，但当前列表里还没有它的频道。回到卡片点「更新此源」采集一次，这里就会列出来。`
        : `还没有抓到频道。回到卡片点「更新此源」采集一次，这里就会列出来。`;
      box.innerHTML = `<p class="chan-empty">${esc(hint)}</p>`;
    } else {
      box.innerHTML = `<p class="chan-empty">抓到的频道 · ${total} 个</p>` + cats.map((c) => {
        const names = channels[c];
        return `<div class="chan-group">`
          + `<div class="chan-group-name">${esc(c)}（${names.length}）</div>`
          + `<div class="chan-chips">${names.map((n) => `<span class="chan-chip" title="${esc(n)}">${esc(n)}</span>`).join("")}</div>`
          + `</div>`;
      }).join("");
    }
  }
  // 配置区：咪咕显示账号表单，央视频显示播放兼容，其它模块显示说明
  const miguCfg = $("miguConfig");
  const other = $("moduleOtherConfig");
  const isMigu = name === "咪咕视频";
  const isYsp = name === "央视频";
  const isPes = name === "第三方聚合源";
  if (miguCfg) miguCfg.hidden = !isMigu;
  if ($("yspConfig")) $("yspConfig").hidden = !isYsp;
  if ($("yspNote")) $("yspNote").hidden = true;
  if ($("pesConfig")) $("pesConfig").hidden = !isPes;
  if ($("pesNote")) $("pesNote").hidden = true;
  if ($("setPesEnabled")) $("setPesEnabled").checked = !!(settings && settings.pes_enabled === true);
  if (other) {
    other.hidden = isMigu || isPes;
    if (!isMigu && !isPes) other.textContent = MODULE_INFO[name] || "这个模块没有单独配置项，开关即可控制是否参与。";
  }
  modal.hidden = false;
}

function closeModuleModal() {
  const modal = $("moduleModal");
  if (modal) modal.hidden = true;
}

// 两个分区各有一颗「保存」，都提交同一份设置（表单控件在 DOM 里始终存在，
// 只是当前页看不到）；按钮和结果提示按传入的 id 区分，不写死。
async function saveSettings(btnId = "btnSaveSettings", noteId = "settingsNote", refreshAfter = true) {
  const btn = $(btnId);
  const note = $(noteId);
  let payload = {
    play_mode: $("setPlayMode") ? $("setPlayMode").value : "direct",
    auto_region: $("setAutoRegion") ? $("setAutoRegion").value === "1" : true,
    region: $("setRegion") ? $("setRegion").value : "",
    isp: $("setIsp") ? $("setIsp").value : "",
    auto_switch: $("setAutoSwitch") ? $("setAutoSwitch").value === "1" : true,
    // 央视频分片经本机转发：默认开，只有明确取消勾选才关
    ysp_relay: $("setYspRelay") ? $("setYspRelay").checked : true,
    // 直连时才用得上的 http 降级，默认开
    ysp_plain: $("setYspPlain") ? $("setYspPlain").checked : true,
    public_url: $("setPublicUrl").value.trim(),
    logo_base: $("setLogoBase") ? $("setLogoBase").value.trim() : "",
    // 飞牛影视台标：勾了就把 tvg-logo 换成公网直链，默认关
    fly_logo: $("setFlyLogo") ? $("setFlyLogo").checked : false,
    // 换台预热（仅央视频）：默认关，面板勾选即时保存
    warm_next: $("setWarmNext") ? $("setWarmNext").checked : false,
    interval_hours: Number($("setInterval").value || 0),
    // 央视频独立更新时刻（空 = 跟随全量）；抽测时刻（空 = 关闭）
    ysp_times: timeRowsValues("yspTimes"),
    measure_times: timeRowsValues("measureTimes"),
    playlist_ttl: Number($("setTtl").value || 1),
    cache_mb: Number($("setCache").value || 96),
    epg_source: $("setEpgSource").value.trim(),
    // 空字符串是有意义的：表示把密码关掉
    secret: $("setSecret") ? $("setSecret").value.trim() : "",
  };
  // 央视频模块弹窗只提交它自己那一项：别的表单控件虽在 DOM 里，用户在这一页
  // 没动过，一起带上等于把别处还没保存的输入顺带写进去。
  if (btnId === "btnYspSave") {
    payload = {
      ysp_relay: $("setYspRelay") ? $("setYspRelay").checked : true,
      ysp_plain: $("setYspPlain") ? $("setYspPlain").checked : true,
    };
  }
  // 「聚合源-优选IP」扫描源开关：只提交这一项，不碰别的模块表单
  if (btnId === "btnPesSave") {
    payload = {
      pes_enabled: $("setPesEnabled") ? $("setPesEnabled").checked : false,
    };
  }
  // 模块开关只在「源数据与订阅地址」页保存时提交，别的页不碰它。
  // 内置卡片(.builtin-toggle)和更多源(.module-row)的开关都带 data-module，
  // 统一往上找这个属性，不写死某一层容器。
  if (btnId === "btnModuleSave") {
    payload.disabled_modules = Array.from(document.querySelectorAll(".module-switch"))
      .filter((el) => !el.checked && !el.disabled)
      .map((el) => el.closest("[data-module]")?.dataset.module)
      .filter(Boolean);
    // 咪咕的启用以卡片开关为准，同时同步给配置块的下拉与后端 migu_enabled
    const miguSwitch = document.querySelector('.builtin-module[data-module="咪咕视频"] .module-switch');
    if (miguSwitch) {
      payload.migu_enabled = miguSwitch.checked;
      if ($("setMiguEnabled")) $("setMiguEnabled").value = miguSwitch.checked ? "1" : "0";
    }
    // 少儿频道独立开关（不混进 disabled_modules——它没有采集源）
    if ($("kidsEnabled")) {
      payload.kids_enabled = $("kidsEnabled").checked;
      payload.kids_cartoons = $("kidsCartoons") ? $("kidsCartoons").checked : true;
    }
    // 「进主订阅」：取消勾选的模块只采集、不进主订阅（自选订阅仍可选）
    payload.main_exclude = Array.from(document.querySelectorAll(".main-switch"))
      .filter((el) => !el.checked)
      .map((el) => el.closest("[data-module]")?.dataset.module)
      .filter(Boolean);
    // 本省官方源的显式启停：湖北移动下默认关闭、可手动打开；不可用（未识别/广电）
    // 时卡片是禁用的，不提交，保留用户之前的表态。
    const localSwitch = document.querySelector('.builtin-module[data-module="本省官方源"] .module-switch');
    if (localSwitch && !localSwitch.disabled) payload.local_source_on = !!localSwitch.checked;
  }
  // 地址族三态：只提交当前弹窗模块的这一项，其它表单控件一概不碰。
  if (btnId === "btnIpModeSave") {
    const picked = document.querySelector('input[name="ipMode"]:checked');
    const value = picked ? picked.value : "auto";
    payload.module_ip_mode = { [currentModuleName]: value };
  }
  // 咪咕账号/画质只在咪咕配置块自己的保存按钮提交。别的页共用一个 saveSettings，
  // 它们的表单控件虽在 DOM 里、但用户没填过，误提交会把账号清空。
  if (btnId === "btnMiguSave") {
    payload.migu_enabled = $("setMiguEnabled").value === "1";
    payload.migu_user_id = $("setMiguUser").value.trim();
    payload.migu_rate = Number($("setMiguRate").value);
    payload.migu_h265 = $("setMiguH265").checked;
    payload.migu_edge_dispatch = $("setMiguEdgeDispatch").checked;
    payload.migu_client_dispatch = $("setMiguDispatch").checked;
    payload.migu_refresh = Number($("setMiguRefresh").value || 360);
    // 令牌留空 = 不修改（后端不回传，前端框每次都是空的）
    const miguToken = $("setMiguToken").value.trim();
    if (miguToken) payload.migu_token = miguToken;
  }
  const btnLabel = btn.textContent;
  btn.disabled = true;
  btn.textContent = "保存中…";
  let saveOk = true;
  let pendingRefresh = null;
  try {
    const r = await fetch("api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const d = await r.json();
    if (d.error) throw new Error(d.error);
    settings = d.settings || settings;
    settingsDirty = false;
    // 密码一变，当前这个地址就失效了：要么跳到新地址，要么回首页。
    // 不跳的话，接下来的轮询全部 401，页面会显示「无法连接服务」。
    const before = String(settings.secret || "");
    const after = String((d.settings && d.settings.secret) || "");
    if (before !== after) {
      const home = after ? `${location.origin}/${encodeURIComponent(after)}/` : `${location.origin}/`;
      note.textContent = after
        ? "密码已改，正在跳到新地址…"
        : "已关闭访问密码，正在返回首页…";
      setTimeout(() => { location.href = home; }, 500);
      return true;
    }
    if (btnId === "btnModuleSave") {
      const st = d.settings || {};
      const cat = st.modules || {};
      const mods = (cat.builtins || []).concat(cat.others || []);
      const on = mods.filter((m) => m.enabled).map((m) => m.name);
      const off = mods.filter((m) => !m.enabled).map((m) => m.name);
      const mainOff = [];
      mods.forEach((m) => { if (m.in_main === false) mainOff.push(m.name); });
      if (cat.kids && cat.kids.in_main === false) mainOff.push(cat.kids.name);
      ((cat.custom && cat.custom.items) || []).forEach((m) => {
        if (m.in_main === false) mainOff.push(m.name);
      });
      note.textContent = `已保存：启用 ${on.length} 个模块（${on.join("、") || "无"}），`
        + `关闭 ${off.length} 个（${off.join("、") || "无"}）。`
        + (mainOff.length ? `不进主订阅：${mainOff.join("、")}（仅供自选订阅）。` : "")
        + "主订阅与自选订阅链接立即按新设置输出；关掉的模块下一轮也不再采集。";
      fillSettings(st);
    } else if (btnId === "btnIpModeSave") {
      const st = d.settings || {};
      const value = ((st.module_ip_mode || {})[currentModuleName]) || "auto";
      const label = { auto: "自适应", ipv4: "仅 IPv4", ipv6: "仅 IPv6" }[value] || "自适应";
      note.hidden = false;
      note.textContent = `已保存：${currentModuleName} 的网络地址族为「${label}」。下一次点播这个模块的频道时生效。`;
      fillSettings(st);
    } else if (btnId === "btnYspSave") {
      const st = d.settings || {};
      const relayed = st.ysp_relay !== false;
      const on = st.ysp_plain !== false;
      const yn = $("yspNote");
      if (yn) {
        yn.hidden = false;
        yn.textContent = relayed
          ? "已保存：央视频分片经本机转发。播放器只连本机，地址族选错了本机会自动换。下次点播生效。"
          : on
            ? "已保存：央视频分片由播放器直连 CDN，按 http 下发。若播放器报错或卡顿，建议重新打开「经本机转发」。"
            : "已保存：央视频分片由播放器直连 CDN，按 https 下发。下次点播生效。";
      }
      fillSettings(st);
    } else if (btnId === "btnPesSave") {
      const st = d.settings || {};
      const on = st.pes_enabled === true;
      const pn = $("pesNote");
      if (pn) {
        pn.hidden = false;
        pn.textContent = on
          ? "已保存：聚合源-优选IP 已开启。请确认「第三方聚合源」模块开关是打开的，再回卡片点一次「更新此源」开始采集。"
          : "已保存：聚合源-优选IP 已关闭。下一轮更新不再抓取它，已采集的线路按「第三方聚合源」模块开关正常保留或过滤。";
      }
      fillSettings(st);
    } else if (btnId === "btnMiguSave") {
      const st = d.settings || {};
      $("miguNote").textContent = `已保存：咪咕${st.migu_enabled === false ? "已关闭" : "已启用"}、`
        + `画质 ${({2: "标清 540p", 3: "高清 720p", 4: "蓝光 1080p", 7: "原画", 9: "4K"})[st.migu_rate] || "标清"}、`
        + `H.265 ${st.migu_h265 === false ? "关" : "开"}、`
        + `客户端就近取流 ${st.migu_client_dispatch === false ? "关" : "开"}。`
        + (st.migu_account_set ? "账号已绑定。" : "当前游客模式。")
        + "画质与开关立即生效；频道有变动时点一次「立即更新源」。";
      fillSettings(st);
    } else if (btnId === "btnRegionSave") {
      // 宽带与省份页：只报这一页关心的三样，别把间隔/缓存也塞进来
      const picked = (id) => {
        const el = $(id);
        return el && el.selectedOptions && el.selectedOptions[0] ? el.selectedOptions[0].textContent : "自动识别";
      };
      note.textContent = `已保存：自动按省取源${d.settings.auto_region === false ? "关闭" : "开启"}，`
        + `省份 ${picked("setRegion")}、运营商 ${picked("setIsp")}、`
        + `自动换源${d.settings.auto_switch === false ? "关闭（画面固定第一条线路）" : "开启"}。`
        + (d.settings.auto_switch === false
          ? "自动换源已关，正在播的台不会再跳线路，重新拉一次播放地址即可生效。"
          : "")
        + (d.settings.auto_region === false
          ? "开关是关的，这一页的选择暂时不生效。"
          : "下一轮更新按这个组合取源，想立刻看效果就点「立即更新源」。");
    } else {
      note.textContent = `已保存：更新间隔 ${d.settings.interval_hours} 小时、`
        + `清单刷新 ${d.settings.playlist_ttl} 秒、分片缓存 ${d.settings.cache_mb} MB、`
        + `自动按省取源${d.settings.auto_region === false ? "关闭" : "开启"}。`
        + "播放器里的地址如果变了，重新拉一次列表即可。";
    }
    if (refreshAfter) pendingRefresh = refresh();
  } catch (e) {
    saveOk = false;
    note.textContent = "保存失败：" + e.message;
  } finally {
    // POST 已落盘、提示已写好：按钮立刻还原。后面的 refresh 只是重新拉一遍状态，
    // 它慢（后台在更新 / 节目单在重建）不该让按钮一直停在「保存中…」。
    btn.disabled = false;
    btn.textContent = btnLabel;
  }
  if (pendingRefresh) {
    try { await pendingRefresh; } catch (_) { /* 刷新失败不影响已保存的结论 */ }
  }
  return saveOk;
}

async function loadRegionOptions() {
  try {
    const r = await fetch("api/region/options", { cache: "no-store" });
    const d = await r.json();
    const prov = $("setRegion");
    const isp = $("setIsp");
    if (prov) {
      for (const p of d.provinces || []) {
        const o = document.createElement("option");
        o.value = p.code;
        o.textContent = p.name;
        prov.appendChild(o);
      }
    }
    if (isp) {
      for (const i of d.isps || []) {
        const o = document.createElement("option");
        o.value = i.code;
        o.textContent = i.name;
        isp.appendChild(o);
      }
    }
  } catch (_) { /* 拿不到选项就只保留「自动识别」 */ }
}

async function probeRegion() {
  const note = $("regionProbeNote");
  const btn = $("btnProbe");
  const province = $("setRegion") ? $("setRegion").value : "";
  const isp = $("setIsp") ? $("setIsp").value : "";
  if (!province || !isp) {
    if (note) { note.hidden = false; note.textContent = "先选好省份和运营商，再检测；只选一个不够。"; }
    return;
  }
  if (btn) btn.disabled = true;
  if (note) { note.hidden = false; note.textContent = "检测中，最多几秒…"; }
  try {
    const r = await fetch("api/region/probe", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ province, isp }),
    });
    const d = await r.json();
    if (d.error) throw new Error(d.error);
    if (note) {
      const lines = [`检测结果：${d.note || ""}`];
      if (Array.isArray(d.verdict)) lines.push(...d.verdict);
      note.style.whiteSpace = "pre-line";
      note.textContent = lines.join("\n");
    }
  } catch (e) {
    if (note) note.textContent = "检测失败：" + e.message;
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function scanProvince() {
  const note = $("regionProbeNote");
  const btn = $("btnScan");
  const province = $("setRegion") ? $("setRegion").value : "";
  if (!province) {
    if (note) { note.hidden = false; note.textContent = "先选一个省份，再点扫描。"; }
    return;
  }
  if (btn) btn.disabled = true;
  if (note) { note.hidden = false; note.textContent = "扫描中，4 家并发拉取公开清单…"; }
  try {
    const r = await fetch("api/region/scan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ province }),
    });
    const d = await r.json();
    if (d.error) throw new Error(d.error);
    const rows = Object.values(d.isps || {}).map((x) => {
      const state = x.state === "ok"
        ? `有清单，约 ${x.entries} 条公网入口`
        : x.state === "missing"
          ? "没有这一份"
          : "取不到（网络问题，稍后重试）";
      return `${x.name}：${state}`;
    });
    if (note) {
      note.style.whiteSpace = "pre-line";
      note.textContent = `本省（${d.province}）公开清单扫描：\n` + rows.join("\n")
        + "\n\n有清单不等于能播，选好组合再点「检测这个组合」看通不通。";
    }
  } catch (e) {
    if (note) note.textContent = "扫描失败：" + e.message;
  } finally {
    if (btn) btn.disabled = false;
  }
}

function gradePillClass(grade) {
  return grade === "4K" ? "g4k" : grade === "1080P" ? "g1080" : grade === "720P" ? "g720" : "";
}

// 速率档位：播放器实际能不能流畅，看这个比看分辨率更准
function rateClass(mbps) {
  if (!mbps) return "";
  if (mbps >= 6) return "fast";
  if (mbps >= 2.5) return "mid";
  return "slow";
}

function rateText(stream) {
  // 码率是这条流本身有多重，测速是 NAS 能不能拉得动，两个都有意义：
  // 优先显示码率，因为它直接决定「这条流需要多少带宽才不卡」
  if (stream.bandwidth_kbps) return `码率 ${(stream.bandwidth_kbps / 1000).toFixed(1)} Mbps`;
  if (stream.speed_mbps) return `测速 ${stream.speed_mbps.toFixed(1)} Mbps`;
  return "未测速";
}

// 2026-11-06T14:30:00+08:00 → 11-06 14:30。卡片里塞不下完整时间戳
function shortTime(value) {
  if (!value) return "-";
  const m = String(value).match(/^\d{4}-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})/);
  return m ? `${m[1]}-${m[2]} ${m[3]}:${m[4]}` : String(value);
}

// 测出来的数字是「本机从这台下载能跑多快」，不是视频码率，鼠标悬停写清楚
function rateTitle(stream) {
  const parts = [];
  if (stream.bandwidth_kbps) parts.push(`码率 ${(stream.bandwidth_kbps / 1000).toFixed(1)} Mbps（分片大小 ÷ 分片时长）`);
  if (stream.speed_mbps) parts.push(`采样下载 ${stream.speed_mbps.toFixed(1)} Mbps（NAS 到 CDN 的下载能力）`);
  if (stream.delay_ms) parts.push(`首字节 ${stream.delay_ms} ms`);
  return parts.join("\n") || "这一轮没测到速率（多半被上游限流，播放不受影响）";
}

function streamMeta(stream) {
  const size = stream.width && stream.height ? `${stream.width}×${stream.height}` : "";
  const rate = rateText(stream);
  const cls = rateClass(stream.speed_mbps);
  return `<span class="pill ${gradePillClass(stream.grade)}">${esc(stream.grade || "未知")}</span>
    ${size ? `<span class="res">${size}</span>` : ""}
    <span class="rate ${cls}" title="${esc(rateTitle(stream))}">${esc(rate)}</span>`;
}

// 当前看的是哪个分组。存进地址栏的 # 里，刷新、收藏、发给家人都能停在同一个分组。
let activeGroup = decodeURIComponent((location.hash || "").replace(/^#/, "")) || "*";

function pickGroup(name) {
  activeGroup = name || "*";
  try {
    const url = activeGroup === "*"
      ? location.pathname + location.search
      : "#" + encodeURIComponent(activeGroup);
    history.replaceState(null, "", url);
  } catch (e) {
    /* 某些内嵌浏览器不给改地址栏，不影响使用 */
  }
  renderChannels(cache);
}

function groupLabel(name) {
  const map = { CCTV: "央视", cctv: "央视", 央视: "央视", 卫视: "卫视" };
  return map[name] || name || "未分组";
}

// 卡片里只放最要紧的两样：画质和码率。分辨率这些挤进来会把窗格撑破。
function cardMeta(stream) {
  if (!stream || !Object.keys(stream).length) return '<span class="dim">没有可用源</span>';
  const rate = rateText(stream);
  // 码率是这条流本身多"重"，不是好坏；只有测速（本机拉得动拉不动）才需要标红标绿
  const cls = stream.bandwidth_kbps ? "" : rateClass(stream.speed_mbps);
  return `<span class="pill ${gradePillClass(stream.grade)}">${esc(stream.grade || "未知")}</span>`
    + `<span class="rate ${cls}" title="${esc(rateTitle(stream))}">${esc(rate)}</span>`;
}

// 浏览器（Chrome/Edge 的 MSE）解不了 H.265，官方源的 1080P 恰恰多是
// H.265——直接播就是 "分片解不出来"。这里优先挑 H.264 那条给面板用，
// 只有整台都是 H.265 时才退回第一条（Safari 之类能解，其余会给出提示）。
function pickPlayable(streams) {
  const usable = streams.filter((s) => s.slug);
  const h264 = usable.find((s) => {
    const c = String(s.codec || "").toLowerCase();
    return c && !c.includes("hvc") && !c.includes("265") && !c.includes("hev");
  });
  return h264 || usable[0] || null;
}

function chanCard(ch) {
  const visible = !ch.hidden;
  const streams = ch.streams || [];
  const pick = pickPlayable(streams);
  const slug = (pick && pick.slug) || "";
  const onlyHevc = Boolean(pick && /hvc|265|hev/i.test(String(pick.codec || "")));
  const more = streams.length > 1 ? `<span class="idx">${streams.length} 路</span>` : "";
  const play = visible
    ? (slug
        ? `<button class="btn mini" data-play="${esc(slug)}" data-name="${esc(ch.name)}"${onlyHevc ? ' title="这台只有 H.265，浏览器多半解不了，建议用外部播放器"' : ""}>播放</button>`
        : `<button class="btn mini" disabled title="这条流来自外部订阅，面板播放需要本机 /live/ 地址">播放</button>`)
    : `<button class="btn mini" data-unhide="${esc(ch.name)}">恢复</button>`;
  const hide = visible
    ? `<button class="btn mini ghost" data-hide="${esc(ch.name)}">隐藏</button>`
    : "";
  return `<article class="chan-card${visible ? "" : " is-hidden"}">
    <div class="chan-top">
      <span class="chan-dot"></span>
      <span class="chan-name" title="${esc(ch.name)}">${esc(ch.name)}</span>
      ${visible ? more : '<span class="pill hidden-pill">已隐藏</span>'}
    </div>
    <div class="chan-meta">${visible ? cardMeta(streams[0]) : '<span class="dim">不上架，随时可恢复</span>'}</div>
    <div class="chan-ops">${play}${hide}</div>
  </article>`;
}

function renderChannels(channels) {
  const box = $("channelList");
  const all = channels || [];
  const keyword = ($("search").value || "").trim().toLowerCase();
  const showHidden = $("showHidden") && $("showHidden").checked;
  const hiddenCount = all.filter((c) => c.hidden).length;

  const badge = $("hiddenCount");
  if (badge) {
    badge.hidden = !hiddenCount;
    badge.textContent = hiddenCount ? `已隐藏 ${hiddenCount}` : "";
  }
  if ($("btnUnhideAll")) $("btnUnhideAll").hidden = !hiddenCount;

  if (!all.length) {
    box.innerHTML = `<p class="empty">暂无数据，点状态区右上角「立即更新源」跑一次。</p>`;
    return;
  }

  // 搜索时在整个列表里找：不然还得先想清楚这个台在哪个分组
  const pool = all.filter((c) => !keyword
    || c.name.toLowerCase().includes(keyword)
    || (c.group || "").toLowerCase().includes(keyword));

  const groups = [];
  const byGroup = new Map();
  for (const ch of pool) {
    const key = ch.group || "";
    if (!byGroup.has(key)) {
      byGroup.set(key, []);
      groups.push(key);
    }
    byGroup.get(key).push(ch);
  }

  let current = keyword ? "*" : activeGroup;
  if (current !== "*" && !byGroup.has(current)) {
    activeGroup = "*";
    current = "*";
  }
  const picked = (current === "*" ? pool : byGroup.get(current) || [])
    .filter((c) => showHidden || !c.hidden || !!keyword);

  if (!pool.length) {
    box.innerHTML = `<p class="empty">没有匹配的频道</p>`;
    return;
  }

  const liveIn = (list) => list.filter((c) => !c.hidden).length;
  const side = [`<button class="group-item${current === "*" ? " is-on" : ""}" data-group="*">
      <span>全部</span><span class="num">${liveIn(pool)}</span></button>`]
    .concat(groups.map((g) => {
      const items = byGroup.get(g);
      return `<button class="group-item${current === g ? " is-on" : ""}" data-group="${esc(g)}">
        <span>${esc(groupLabel(g))}</span><span class="num">${liveIn(items)}</span></button>`;
    }))
    .join("");

  const items = current === "*" ? [] : byGroup.get(current) || [];
  const canHide = items.some((c) => !c.hidden);
  const canShow = items.some((c) => c.hidden);
  const title = current === "*"
    ? (keyword ? `搜索「${esc($("search").value.trim())}」` : "全部频道")
    : groupLabel(current);
  const tools = current === "*" ? "" : `
    ${canHide ? `<button class="btn mini ghost" data-hide-group="${esc(current)}">隐藏本组</button>` : ""}
    ${canShow ? `<button class="btn mini ghost" data-unhide-group="${esc(current)}">恢复本组</button>` : ""}`;

  box.innerHTML = `<aside class="chan-side">${side}</aside>
    <div class="chan-main">
      <div class="chan-head">
        <h3>${title}<span class="num">${picked.length}</span></h3>
        <div class="chan-tools">${tools}</div>
      </div>
      <div class="chan-grid">${picked.map(chanCard).join("")}</div>
    </div>`;

  let liveChannels = 0;
  const counts = {};
  for (const ch of all) {
    if (ch.hidden) continue;
    liveChannels += 1;
    for (const s of ch.streams || []) {
      const key = s.grade || "未知";
      counts[key] = (counts[key] || 0) + 1;
    }
  }
  // 顶部四张卡和「我的频道」用同一套口径：当前启用的源、排除隐藏台
  if ($("statChannels")) $("statChannels").textContent = `${liveChannels}`;
  $("statGrades").textContent = gradeText(counts) || "-";
  // 顶部的「直播流」跟着隐藏 / 关模块一起减，否则数字不动，看着像没生效
  if ($("statStreams")) {
    const streams = all.filter((c) => !c.hidden).reduce((n, c) => n + (c.streams || []).length, 0);
    $("statStreams").textContent = `${streams}`;
  }
}

function gradeText(counts) {
  return Object.entries(counts || {})
    .sort((a, b) => b[1] - a[1])
    .map(([grade, n]) => `${grade}×${n}`)
    .join("  ");
}

async function loadChannels() {
  try {
    const r = await fetch("api/channels", { cache: "no-store" });
    const d = await r.json();
    const rows = d.channels || [];
    // 5 秒轮询一次，数据没变就别重建 DOM——重建会把列表滚动位置顶回顶部
    const key = JSON.stringify(rows);
    if (key === cacheKey) return;
    cacheKey = key;
    cache = rows;
    renderChannels(cache);
  } catch (e) {
    /* 忽略：状态接口会给出错误提示 */
  }
}

async function setHidden(names, hidden) {
  const list = (Array.isArray(names) ? names : [names]).filter(Boolean);
  if (!list.length) return;
  try {
    const r = await fetch("api/hidden", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ names: list, hidden }),
    });
    const d = await r.json();
    if (d.error) throw new Error(d.error);
    await Promise.all([loadChannels(), loadStatus()]);
  } catch (e) {
    $("log").textContent = "隐藏操作失败：" + e;
  }
}

function hideGroup(group) {
  const names = cache
    .filter((c) => (c.group || "") === group && !c.hidden)
    .map((c) => c.name);
  setHidden(names, true);
}

function unhideAll() {
  setHidden(cache.filter((c) => c.hidden).map((c) => c.name), false);
}

function unhideGroup(group) {
  const names = cache
    .filter((c) => (c.group || "") === group && c.hidden)
    .map((c) => c.name);
  setHidden(names, false);
}

async function triggerUpdate() {
  $("btnUpdate").disabled = true;
  try {
    const r = await fetch("api/update", { method: "POST" });
    const d = await r.json();
    $("log").textContent = d.message || "";
  } catch (e) {
    $("log").textContent = "触发失败：" + e;
  }
  setTimeout(refresh, 600);
}

// 模块卡片「更新此源」：一步到位。
// 先把当前所有开关（用户刚打开/关掉的）保存下去，再带模块名触发增量更新——
// 这样新打开的模块此刻是 enabled 状态，后端才采得到；顺序反了会漏采。
// 分开两个请求而不是塞进一个接口，是为了复用已有的设置保存逻辑（含密码校验）。

// 专用提示条：moduleStatus 会被 5 秒轮询的 fillSettings 改写，进度/结果放这里才留得住。
function setModuleUpdateNote(text, cls) {
  const note = $("moduleUpdateNote");
  if (!note) return;
  note.hidden = false;
  note.className = "hint result" + (cls ? " " + cls : "");
  note.textContent = text;
}

function fmtElapsed(sec) {
  const total = Math.max(0, Math.round(Number(sec) || 0));
  if (total < 60) return `${total} 秒`;
  return `${Math.floor(total / 60)} 分 ${total % 60} 秒`;
}

// 当前某模块在列表里有多少频道（用于更新前后对比）。
function moduleCardCount(name) {
  const mods = (settings && settings.modules) || {};
  if (name === "少儿频道") return Number((mods.kids || {}).count) || 0;
  const all = (mods.builtins || []).concat(mods.others || []);
  const hit = all.find((m) => String(m.name || "") === name);
  return hit ? Number(hit.count) || 0 : 0;
}

// 从运行日志里挑出最后一条属于采集/探测阶段的进度，整理成「探测 26/91（29%）」。
// 找不到进度行就用最后一条阶段日志截断显示，至少让人看到它在动。
function updateProgressSummary(d) {
  const logs = Array.isArray(d && d.logs) ? d.logs : [];
  const stage = /^\[(?:采集|模板|源|抽测|探测|官方源|去重|归一化|分组|匹配|剔除|过滤|增量|写盘|输出)/;
  let chosen = "";
  for (let i = logs.length - 1; i >= 0; i--) {
    const body = String(logs[i] || "").trim().replace(/^\[\d{1,2}:\d{2}:\d{2}\]\s*/, "");
    if (stage.test(body)) { chosen = body; break; }
  }
  if (!chosen) return "";
  const tag = (chosen.match(/^\[([^\]]+)\]/) || [null, ""])[1];
  const frac = chosen.match(/(\d+)\s*\/\s*(\d+)/);
  if (frac) {
    const done = Number(frac[1]);
    const total = Number(frac[2]);
    const pct = total > 0 ? Math.min(100, Math.round(done * 100 / total)) : 0;
    return `${tag ? tag + " " : ""}${done}/${total}（${pct}%）`;
  }
  const text = tag ? chosen.replace(/^\[[^\]]+\]\s*/, "") : chosen;
  return text.length > 56 ? text.slice(0, 56) + "…" : text;
}

function stopModuleWatch() {
  moduleWatch = null;
  if (moduleWatchTimer) {
    clearTimeout(moduleWatchTimer);
    moduleWatchTimer = 0;
  }
}

// 更新是异步任务：每秒查一次状态，把进度写进提示条；结束后给出完成/失败结果。
async function pollModuleWatch() {
  moduleWatchTimer = 0;
  const watch = moduleWatch;
  if (!watch) return;
  let d;
  try {
    const r = await fetch("api/status", { cache: "no-store" });
    d = await r.json();
  } catch (e) {
    if (moduleWatch === watch) {
      setModuleUpdateNote(`正在更新「${watch.name}」，暂时连不上服务（${e.message || e}），重试中…`, "busy");
      moduleWatchTimer = setTimeout(pollModuleWatch, 1500);
    }
    return;
  }
  if (moduleWatch !== watch) return;  // 已被新的任务观察取代
  lastStatus = d;
  if (d.running) {
    const elapsed = d.update_elapsed != null
      ? d.update_elapsed : (Date.now() - watch.startedAt) / 1000;
    const prog = updateProgressSummary(d);
    setModuleUpdateNote(
      `正在只更新「${watch.name}」… 已用 ${fmtElapsed(elapsed)}`
      + (prog ? ` · ${prog}` : "")
      + "。采集和探测是串行的，需要一会儿；完成后这里会自动显示结果。",
      "busy"
    );
    // 立刻把卡片状态改成「更新中…」，不等 5 秒轮询
    if (!settingsDirty && d.settings) {
      settings = d.settings;
      fillSettings(settings);
    }
    moduleWatchTimer = setTimeout(pollModuleWatch, 1000);
    return;
  }
  // 任务已结束
  stopModuleWatch();
  if (d.settings && !settingsDirty) settings = d.settings;
  const secs = d.last_duration != null
    ? d.last_duration : (Date.now() - watch.startedAt) / 1000;
  if (d.last_error) {
    setModuleUpdateNote(`「${watch.name}」更新失败（用时 ${fmtElapsed(secs)}）：${d.last_error}`, "err");
  } else {
    const after = moduleCardCount(watch.name);
    const total = Number(((d.report || {}).channels_matched)) || 0;
    const delta = after - watch.before;
    const detail = after > 0
      ? `本模块现有 ${after} 个频道${delta > 0 ? `（本次新增 ${delta} 个）` : "（数量没有增加）"}，`
        + `列表共 ${total || "-"} 个频道。`
      : "本次没有采到可用频道，原因见「运行日志」。";
    setModuleUpdateNote(`「${watch.name}」更新完成（用时 ${fmtElapsed(secs)}）：` + detail);
  }
  // 结果文件刚换，刷新频道和卡片计数；注意放在写提示之后，refresh 不会再覆盖提示条
  await refresh();
}

async function updateOneModule(name) {
  // 当前已有任务在跑：不重复触发，直接说明在更新哪个、为什么按钮不可用
  if (lastStatus && lastStatus.running) {
    const active = String(lastStatus.update_module || "");
    setModuleUpdateNote(
      active
        ? `已有任务正在更新「${active}」，等它完成后再点「${name}」。`
        : "已有全量更新在跑，等它完成后再点「更新此源」。",
      "busy"
    );
    return;
  }
  // 找到这张卡片上的按钮立刻进入「更新中…」，同时禁用避免连点
  const card = document.querySelector(`.builtin-module[data-module="${CSS.escape(name)}"]`);
  const btn = card ? card.querySelector("[data-update]") : null;
  const restoreBtn = () => {
    if (!btn) return;
    btn.disabled = false;
    btn.textContent = "更新此源";
    btn.classList.remove("is-busy");
  };
  if (btn) {
    btn.disabled = true;
    btn.textContent = "更新中…";
    btn.classList.add("is-busy");
  }
  const before = moduleCardCount(name);
  const startedAt = Date.now();
  setModuleUpdateNote(`正在保存开关并启动只更新「${name}」…`, "busy");
  try {
    // 不在这里整页刷新：等更新跑完再刷新，避免中途按钮被重绘回可点状态
    const saved = await saveSettings("btnModuleSave", "moduleNote", false);
    if (saved === false) {
      setModuleUpdateNote(`「${name}」未更新：上面的开关保存失败，先处理保存提示。`, "err");
      restoreBtn();
      return;
    }
    setModuleUpdateNote(`开关已保存，正在启动只更新「${name}」…`, "busy");
    const r = await fetch("api/update", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ module: name }),
    });
    const d = await r.json();
    if (d.error) throw new Error(d.error);
    if (d.started) {
      stopModuleWatch();
      moduleWatch = { name, startedAt, before };
      lastStatus = Object.assign({}, lastStatus || {}, { running: true, update_module: name });
      setModuleUpdateNote(
        `已开始只更新「${name}」，其它源保持不动。正在采集和探测，进度会实时显示在这里…`,
        "busy"
      );
      if (!settingsDirty && settings) fillSettings(settings);
      moduleWatchTimer = setTimeout(pollModuleWatch, 400);
    } else {
      // 后端说已有任务：把那个任务的进度也接过来显示，别只弹一句「已有任务」
      const active = String(d.active_module || (lastStatus && lastStatus.update_module) || "");
      if (active) {
        stopModuleWatch();
        moduleWatch = { name: active, startedAt: Date.now(), before: moduleCardCount(active) };
        lastStatus = Object.assign({}, lastStatus || {}, { running: true, update_module: active });
        setModuleUpdateNote(
          `已有任务正在更新「${active}」，等它完成后再试「${name}」；下面是它的进度…`,
          "busy"
        );
        if (!settingsDirty && settings) fillSettings(settings);
        moduleWatchTimer = setTimeout(pollModuleWatch, 400);
      } else {
        setModuleUpdateNote(d.message || "已有任务在执行，稍后再试。", "busy");
        restoreBtn();
      }
    }
  } catch (e) {
    setModuleUpdateNote(`「${name}」更新失败：` + (e.message || e), "err");
    restoreBtn();
  }
}

async function checkUpdate() {
  const btn = $("btnCheckUpdate");
  const out = $("updateResult");
  btn.disabled = true;
  out.className = "update-result";
  out.textContent = "检查中…";
  try {
    const r = await fetch("api/version?check=1", { cache: "no-store" });
    const d = await r.json();
    if (d.error) {
      out.className = "update-result err";
      // 每个源的失败原因都很长，正文只放结论，细节挂在 title 里
      out.textContent = "检查失败：" + (d.error_hint || "连不上更新服务器，稍后再试");
      out.title = [d.error, d.error_hint].filter(Boolean).join("\n");
    } else if (d.has_update) {
      out.className = "update-result warn";
      out.textContent = `有新版 v${d.latest}，换新镜像重启即可`;
      out.title = `当前 v${d.current}，来源 ${d.source || "-"}`;
    } else {
      out.className = "update-result ok";
      out.textContent = `已是最新（仓库 v${d.latest}）`;
      out.title = `来源 ${d.source || "-"}`;
    }
  } catch (e) {
    out.className = "update-result err";
    out.textContent = "检查失败：" + e;
  } finally {
    btn.disabled = false;
  }
}

/* ---------------- 面板内播放 ---------------- */
// HLS 直播天生滞后：服务端把上游那 3 片拼成 6 片窗口（约 30 秒），播放器从
// 末尾往前 3 片起步（约 15 秒），所以进度条上的 0:17 是「窗口里的位置」，
// 不是延迟在变大。这里显示真实的「距直播最新位置还差几秒」，落后太多会自动
// 加速追回去。**liveSyncDurationCount 必须小于窗口片数**，否则播放器退回窗口
// 开头、缓冲只剩零点几秒，播到尾巴必停。

let hls = null;
let playerSlug = "";
let playerName = "";
let statsTimer = null;
let netRetries = 0;
let mediaRetries = 0;
// 画面卡住的自救：上一步播到哪、什么时候还在往前走
let lastTime = 0;
let lastProgressAt = 0;
let restartTimer = null;
let restarts = 0;
// 上一次整条重开的时刻。成功往前播满一分钟就把 restarts 清零——否则一场
// 直播断几次就把 8 次额度用完，之后再也不救，用户看到的就是「卡住不动」。
let restartAt = 0;
// 卡住时先原地重载清单（保住缓冲）的次数，画面一往前走就清零
let softReloads = 0;

function playerLatency() {
  const v = $("playerVideo");
  if (hls && Number.isFinite(hls.latency)) return hls.latency;
  try {
    const s = v.seekable;
    if (s && s.length) return Math.max(0, s.end(s.length - 1) - v.currentTime);
  } catch (_) { /* 直播刚开始时 seekable 是空的 */ }
  return null;
}

function playerStats() {
  const v = $("playerVideo");
  const parts = [];
  const delay = playerLatency();
  if (delay != null) parts.push(`延迟 ${delay.toFixed(1)}s`);

  try {
    let buffered = 0;
    for (let i = 0; i < v.buffered.length; i++) {
      if (v.currentTime >= v.buffered.start(i) - 1 && v.currentTime <= v.buffered.end(i) + 1) {
        buffered = v.buffered.end(i) - v.currentTime;
        break;
      }
    }
    if (buffered > 0) parts.push(`缓冲 ${buffered.toFixed(1)}s`);
  } catch (_) { /* ignore */ }

  if (v.videoWidth) parts.push(`${v.videoWidth}×${v.videoHeight}`);
  if (hls && hls.levels && hls.currentLevel >= 0) {
    const level = hls.levels[hls.currentLevel];
    if (level && level.bitrate) parts.push(`${(level.bitrate / 1e6).toFixed(1)} Mbps`);
  }

  // 卡死看门狗：正在播却一直不往前走，就是「这十几秒播完了、新的没来」。
  // 上游清单冻住时不会有任何报错，只能靠这个发现。
  const now = Date.now();
  if (!v.paused && !v.seeking && v.currentTime > lastTime + 0.05) {
    lastTime = v.currentTime;
    lastProgressAt = now;
    softReloads = 0;
    // 重开之后能顺畅播满一分钟，说明刚才那次是偶发，把额度还回去。
    if (restartAt && now - restartAt > 60000) {
      restarts = 0;
      restartAt = 0;
    }
  }
  const stuckMs = lastProgressAt ? now - lastProgressAt : 0;
  if (!v.paused && stuckMs > 3000) {
    parts.push(`画面停住 ${Math.floor(stuckMs / 1000)}s`);
  }
  $("playerStats").textContent = parts.join(" · ") || "连接中…";

  if (!v.paused && stuckMs > 3000 && stuckMs < 50000) {
    $("playerTip").textContent = stuckMs > 6000
      ? "上游一直没给新分片，正在换票重连…"
      : "等上游给下一段——上游清单 5 秒才滚一片，稍等一下。";
  }
  // 卡住先「原地重载清单」，别急着销毁播放器：服务端刚换完票的几秒里，
  // 手里那几秒缓冲是唯一的救命稻草，一销毁就全丢了。连续多次救不回来才重开。
  //
  // 阈值按**播放器实际缓冲**来（内置播放器实测 8 秒左右）：6 秒先试着重载
  // 清单，10 秒还没动静就整条重开。过去要到 24 秒才重开，而服务端的退避上限
  // 一旦超过缓冲，画面早就耗干了——用户看到的就是「转一下圈然后彻底不动」。
  if (!v.paused && stuckMs > 10000 && restarts < 8) {
    softReloads = 0;
    restartPlayer("画面停住了");
  } else if (!v.paused && stuckMs > 6000 && softReloads < 3) {
    softReloads += 1;
    if (hls) {
      try { hls.startLoad(); } catch (_) { /* ignore */ }
    }
  }

  const badge = $("playerBadge");
  if (badge) {
    badge.hidden = false;
    badge.classList.toggle("warn", delay != null && delay > 25);
    badge.textContent = delay != null && delay > 25 ? "落后较多" : "直播";
  }
}

function stopStats() {
  if (statsTimer) clearInterval(statsTimer);
  statsTimer = null;
}

function closePlayer() {
  stopStats();
  if (restartTimer) {
    clearTimeout(restartTimer);
    restartTimer = null;
  }
  lastTime = 0;
  lastProgressAt = 0;
  softReloads = 0;
  const v = $("playerVideo");
  try { v.pause(); } catch (_) { /* ignore */ }
  if (hls) {
    try { hls.destroy(); } catch (_) { /* ignore */ }
    hls = null;
  }
  v.removeAttribute("src");
  v.load();
  $("playerMask").hidden = true;
  playerSlug = "";
}

function goLive() {
  const v = $("playerVideo");
  let target = null;
  if (hls && Number.isFinite(hls.liveSyncPosition)) {
    target = hls.liveSyncPosition;
  } else {
    try {
      const s = v.seekable;
      if (s && s.length) target = Math.max(0, s.end(s.length - 1) - 6);
    } catch (_) { /* ignore */ }
  }
  if (target != null) {
    try { v.currentTime = target; } catch (_) { /* ignore */ }
    v.play().catch(() => {});
    $("playerTip").textContent = "已跳到最新位置。再落后就再点一次。";
  }
}

function failPlayer(message) {
  $("playerStats").textContent = "播放失败：" + message;
  $("playerBadge").hidden = true;
  // 必须先停掉每秒刷新的状态栏，否则这句话一秒后就被「连接中…」盖掉了
  stopStats();
}

function openPlayer(slug, name, keepRestarts) {
  const v = $("playerVideo");
  closePlayer();
  playerSlug = slug;
  playerName = name || slug;
  netRetries = 0;
  mediaRetries = 0;
  if (!keepRestarts) restarts = 0;
  $("playerTitle").textContent = playerName;
  $("playerMask").hidden = false;
  $("playerStats").textContent = keepRestarts ? "重连中…" : "正在取清单…";
  $("playerBadge").hidden = true;
  if (!keepRestarts) {
    $("playerTip").textContent =
      "直播流本身就比电视台晚 2~3 个分片（这台约 15 秒）。进度条上的 0:17 是「当前可播窗口里的位置」，不是延迟在变大。";
  }
  stopStats();
  statsTimer = setInterval(playerStats, 1000);

  const url = absUrl(`live/${encodeURIComponent(slug)}.m3u8`);

  // Safari / iOS 原生就能播 HLS，不需要也不该用 hls.js
  if (v.canPlayType("application/vnd.apple.mpegurl")) {
    v.src = url;
    v.play().catch(() => {});
    return;
  }
  if (!window.Hls || !window.Hls.isSupported()) {
    failPlayer("这个浏览器不支持 HLS，请用 Chrome / Edge / Safari，或把地址复制到播放器里");
    return;
  }

  hls = new Hls({
    // 不开低延迟模式：那套要清单支持 _HLS_msn 阻塞式重载，上游的清单没有，
    // 播放器会当成「返回得太快=没新东西」立刻再问一次，几十秒就把本机的
    // 上游配额抽干，接着清单拿不到、画面停在播完的那十几秒上。
    lowLatencyMode: false,
    // 服务端的窗口是 6 片（约 30 秒），播放器从这里往后数 3 片起步，等于落后
    // 直播约 15 秒、手里还攥着 15 秒余量。**这个数必须小于窗口片数**：以前写的
    // 是 8，而窗口只有 6 片，hls.js 找不到「倒数第 8 片」，只好退回窗口开头，
    // 于是进度条一直停在 0:17 的窗口里、缓冲只有零点几秒，播到尾巴必停。
    liveSyncDurationCount: 3,
    // 落后超过 6 片（30 秒）就硬跳回直播边缘，别让延迟一路滚下去
    liveMaxLatencyDurationCount: 6,
    maxLiveSyncPlaybackRate: 1.1,
    backBufferLength: 20,
    // 窗口只有 30 秒，要 90 秒的缓冲等于永远填不满，只会让播放器贴着边缘追
    maxBufferLength: 24,
    manifestLoadingTimeOut: 15000,
    fragLoadingTimeOut: 20000,
    // 上游时不时回一两次 403/超时，重试要够多，别一次就判死
    manifestLoadingMaxRetry: 8,
    manifestLoadingRetryDelay: 1000,
    levelLoadingMaxRetry: 8,
    levelLoadingRetryDelay: 1000,
    fragLoadingMaxRetry: 8,
    fragLoadingRetryDelay: 800,
  });
  hls.loadSource(url);
  hls.attachMedia(v);
  hls.on(Hls.Events.MANIFEST_PARSED, () => {
    v.play().catch(() => {
      $("playerTip").textContent = "浏览器拦了自动播放，点一下画面中间的播放按钮即可。";
    });
  });
  hls.on(Hls.Events.ERROR, (_evt, data) => {
    if (!data.fatal) return;
    if (data.type === Hls.ErrorTypes.NETWORK_ERROR) {
      // 先原地重载清单，保住已经缓冲的窗口——限流时整条重开反而把
      // 救命的那几十秒缓冲全丢掉。只有连续多次原地重载都失败，才整条重开。
      netRetries += 1;
      if (netRetries <= 6) {
        $("playerStats").textContent = `上游抖动，第 ${netRetries} 次续传…`;
        setTimeout(() => { if (hls) hls.startLoad(); }, 1500);
      } else {
        restartPlayer(`取不到新的清单（第 ${netRetries} 次），重连中…`);
      }
      return;
    }
    if (data.type === Hls.ErrorTypes.MEDIA_ERROR && mediaRetries < 2) {
      mediaRetries += 1;
      $("playerStats").textContent = `解码出错，第 ${mediaRetries} 次修复…`;
      if (hls) hls.recoverMediaError();
      return;
    }
    failPlayer(playerErrorText(data));
  });
}

// 整条重开：销毁再建，等于让服务端重新换一次票。
// 「播完十几秒停住」这类卡死靠重载清单救不回来，只能这么办。
function restartPlayer(reason) {
  if (!playerSlug || restartTimer) return;
  if (restarts >= 8) {
    failPlayer("这个台连续重连都拿不到新分片，多半是上游限流了，过几分钟再点");
    return;
  }
  restarts += 1;
  restartAt = Date.now();
  $("playerTip").textContent = reason + " 上游清单可能冻住了，换票重取。";
  restartTimer = setTimeout(() => {
    restartTimer = null;
    if (!playerSlug) return;
    const slug = playerSlug;
    const name = playerName;
    openPlayer(slug, name, true);
  }, 2000);
}

// 把 hls.js 的错误码翻译成「下一步该干嘛」：绝大多数人卡在这里时，
// 真正需要知道的是去改哪个开关，而不是 fragLoadError 这种内部名词。
function playerErrorText(data) {
  const detail = data.details || "";
  const status = data.response && data.response.code;
  if (detail === "manifestLoadError" || detail === "manifestLoadTimeOut") {
    return "取不到清单——多半是上游正在限流，等一分钟再点；面板顶部会说明";
  }
  if (detail === "fragLoadError" || detail === "fragLoadTimeOut"
      || detail === "levelLoadError" || detail === "levelLoadTimeOut") {
    if (status === 403) {
      return "分片被 CDN 拒了（403）——这个台刚到时限流，或分片已过期，换台再回来。"
        + "多个台都这样，就到「运行设置」把播放方式换成 proxy 再试。";
    }
    return "分片取不到，多半是 CDN 不允许浏览器直连（跨域被拦）。"
      + "到「运行设置」把播放方式改成 proxy 保存，再点这个台。";
  }
  if (detail === "bufferStalledError") {
    return "缓冲停住了——点右下角「回到直播」追上去。";
  }
  if (detail === "fragParsingError") {
    return "分片解不出来：这台是 H.265，浏览器解不了（VLC、观屿这类播放器可以）。"
      + "点「关闭」换一个台，或者用「复制地址」丢给外部播放器。";
  }
  return detail || data.type || "未知错误";
}

// ---------------- 自定义源 ----------------
// 源名就是订阅里的分组名。裸流（rtp2http 那类）原样下发、播放器直连，
// 所以面板只标「直连 / 转发」，不给「播放方式」做 CDN 那种二选——本地源前面没有 CDN。
let customSources = [];
// 自选订阅：编辑器里勾选的模块 token、正在编辑的预设 id
let customSubEditing = "";
let customSubPick = new Set();
let customSubModSig = "";
let customSubPresetSig = "";
let customModes = [];
let editingCustomId = "";

function customNote(text, error = false) {
  const el = $("customStatus");
  if (!el) return;
  el.hidden = !text;
  el.textContent = text || "";
  el.style.color = error ? "#c0392b" : "";
}

function fillCustomModes() {
  const sel = $("customMode");
  if (!sel || sel.dataset.filled === "1") return;
  sel.innerHTML = "";
  const modes = customModes.length ? customModes : [{ value: "auto", label: "自动识别" }];
  modes.forEach((m) => {
    const opt = document.createElement("option");
    opt.value = m.value;
    opt.textContent = m.label;
    sel.appendChild(opt);
  });
  sel.dataset.filled = "1";
}

async function loadCustomSources() {
  try {
    const r = await fetch("api/custom_sources", { cache: "no-store" });
    const d = await r.json();
    if (d.error) throw new Error(d.error);
    customSources = Array.isArray(d.sources) ? d.sources : [];
    customModes = Array.isArray(d.modes) ? d.modes : [];
    fillCustomModes();
    renderCustomSources();
  } catch (e) {
    customNote(`读取自定义源失败：${e.message}`, true);
  }
}

function renderCustomSources() {
  const box = $("customList");
  if (!box) return;
  box.innerHTML = "";
  updateCustomSummary();
  if (!customSources.length) {
    const empty = document.createElement("p");
    empty.className = "hint";
    empty.textContent = "还没有自定义源。填一条地址点「添加」，更新一轮后订阅里就会多一个分组。";
    box.appendChild(empty);
    return;
  }

  customSources.forEach((item) => {
    const row = document.createElement("div");
    row.className = "module-row";
    row.dataset.module = item.name;

    const main = document.createElement("div");
    main.className = "custom-row-main";
    const name = document.createElement("span");
    name.className = "custom-row-name";
    name.textContent = item.name;
    const meta = document.createElement("span");
    meta.className = "custom-row-meta";
    const modeLabel = (customModes.find((m) => m.value === item.mode) || {}).label || "自动识别";
    const lines = String(item.lines || "");
    const where = lines ? `逐行 ${lines.split("\n").length} 条` : (item.url || "（没填地址）");
    const ledMap = ((((lastStatus || {}).settings || {}).modules || {}).custom || {}).ledgers || {};
    const led = ledgerShort(ledMap[item.name]);
    meta.textContent = `${modeLabel} · ${where}` + (led ? ` · 上次 ${led}` : "");
    if (led) meta.title = ledgerText(ledMap[item.name]);
    main.append(name, meta);

    const actions = document.createElement("div");
    actions.className = "custom-row-actions";

    const toggle = document.createElement("input");
    toggle.type = "checkbox";
    toggle.checked = item.enabled !== false;
    toggle.title = "关掉后不再采集这个源，主订阅和自选订阅都不会出现";
    toggle.addEventListener("change", () => {
      const next = customSources.map((x) => (x.id === item.id ? { ...x, enabled: toggle.checked } : x));
      saveCustomSources(next, `已${toggle.checked ? "启用" : "停用"}「${item.name}」`);
    });

    const edit = document.createElement("button");
    edit.className = "btn";
    edit.type = "button";
    edit.textContent = "编辑";
    edit.addEventListener("click", () => startEditCustom(item));

    const del = document.createElement("button");
    del.className = "btn";
    del.type = "button";
    del.textContent = "删除";
    del.addEventListener("click", () => {
      if (!window.confirm(`删除「${item.name}」？订阅里这个分组会消失。`)) return;
      saveCustomSources(customSources.filter((x) => x.id !== item.id), `已删除「${item.name}」`);
    });

    const excludedNow = new Set(Array.isArray(settings.main_exclude) ? settings.main_exclude : []);
    const mainToggle = document.createElement("label");
    mainToggle.className = "main-sub-inline";
    mainToggle.title = "取消后只采集、不进主订阅，只供自选订阅按需选择；改完点上方「保存配置」生效";
    const mainSw = document.createElement("input");
    mainSw.type = "checkbox";
    mainSw.className = "main-switch";
    mainSw.checked = !excludedNow.has(item.name);
    mainToggle.append(mainSw, document.createTextNode(" 进主订阅"));

    actions.append(toggle, mainToggle, edit, del);
    row.append(main, actions);
    box.appendChild(row);
  });
}

// 卡片头部的状态行和标签：和上面几张模块卡一个样子，不打开表单也能看出有几个源。
function updateCustomSummary() {
  const line = $("customStatusLine");
  const chips = $("customChips");
  const total = customSources.length;
  const on = customSources.filter((x) => x.enabled !== false).length;
  if (line) {
    if (!total) line.textContent = "○ 还没有自定义源 · 展开填一条地址就能加";
    else if (!on) line.textContent = `○ 共 ${total} 个，全部已停用`;
    else line.textContent = `● 已添加 ${total} 个 · 启用 ${on} 个 · 订阅里各成一个分组`;
    line.className = `builtin-status ${on ? "on" : "off"}`;
  }
  if (chips) {
    chips.hidden = !on;
    chips.innerHTML = customSources
      .filter((x) => x.enabled !== false)
      .slice(0, 8)
      .map((x) => `<span class="builtin-chip">${esc(x.name)}</span>`)
      .join("");
  }
}

async function saveCustomSources(list, okText) {
  try {
    const r = await fetch("api/custom_sources", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sources: list }),
    });
    const d = await r.json();
    if (d.error) throw new Error(d.error);
    customSources = Array.isArray(d.sources) ? d.sources : list;
    renderCustomSources();
    customNote(`${okText || "已保存"}。停用或删除即时生效；新增或改地址需点一次「立即更新源」，订阅里才会出现新分组。`);
  } catch (e) {
    customNote(`保存失败：${e.message}`, true);
  }
}

function startEditCustom(item) {
  editingCustomId = item.id;
  $("customName").value = item.name || "";
  $("customUrl").value = item.url || "";
  $("customMode").value = item.mode || "auto";
  $("customUa").value = item.ua || "";
  $("customLines").value = item.lines || "";
  $("btnCustomAdd").textContent = "保存修改";
  $("btnCustomCancel").hidden = false;
  customNote(`正在编辑「${item.name}」，改完点「保存修改」`);
}

function resetCustomForm(keepNote = false) {
  editingCustomId = "";
  ["customName", "customUrl", "customUa", "customLines"].forEach((id) => {
    if ($(id)) $(id).value = "";
  });
  if ($("customMode")) $("customMode").value = "auto";
  $("btnCustomAdd").textContent = "添加";
  $("btnCustomCancel").hidden = true;
  // 保存成功后的提示要留着给用户看，所以只有「取消」才清空
  if (!keepNote) customNote("");
}

// --------------------------------------------------------------------------- //
// 自选订阅：勾模块 → 生成独立 M3U 链接；可保存多组预设（存 panel.json）
// --------------------------------------------------------------------------- //

function customSubNote(text, isErr = false) {
  const el = $("customSubNote");
  if (!el) return;
  el.hidden = !text;
  el.className = `hint result${isErr ? " err" : " ok"}`;
  el.textContent = text || "";
}

function newCustomSubId() {
  return `cs_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 7)}`;
}

// 可供自选订阅挑选的模块清单：固定模块顺序和面板卡片一致（按后端的 catalog.order：
// 默认是 湖北移动源 → 央视频 → 本省官方源 → 咪咕视频 → 少儿频道 → 第三方聚合源，
// 官方直连已并入第三方聚合源；面板拖拽排序后跟着变），之后是自定义源 → 更多源
function customSubModules() {
  const cat = (settings && settings.modules) || {};
  const order = Array.isArray(cat.order) ? cat.order : [];
  const rank = (name) => {
    const i = order.indexOf(String(name || ""));
    return i < 0 ? 9999 : i;
  };
  const fixed = [];
  (cat.builtins || []).forEach((m) => {
    fixed.push({ token: m.key || m.name, name: m.name, collected: !!m.enabled });
  });
  const kids = cat.kids || {};
  if (kids.name) {
    fixed.push({
      token: kids.key || "kids",
      name: kids.name,
      collected: settings.kids_enabled !== false,
    });
  }
  fixed.sort((a, b) => rank(a.name) - rank(b.name));
  const out = fixed;
  const customItems = (cat.custom && Array.isArray(cat.custom.items)) ? cat.custom.items : [];
  customItems.forEach((x) => out.push({
    token: x.key || `x:${x.name}`,
    name: x.name,
    collected: !!x.enabled,
  }));
  (cat.others || []).forEach((m) => out.push({
    token: m.key || `x:${m.name}`,
    name: m.name,
    collected: !!m.enabled,
  }));
  return out;
}

function customSubLink(presetId) {
  const id = String(presetId || "").trim();
  if (!id) return "";
  // 预设订阅只认 ?sub=<预设id>：删除预设后链接立即 404，改模块链接内容跟着变
  return `${base()}/playlist.m3u?sub=${encodeURIComponent(id)}`;
}

function customSubModName(token) {
  const hit = customSubModules().find((m) => m.token === token);
  if (hit) return hit.name;
  return String(token || "").replace(/^x:/, "");
}

function updateCustomSubPreview() {
  const input = $("customSubUrl");
  if (!input) return;
  // 只有已保存的预设才有链接：编辑已有预设时显示它的 ?sub= 地址；
  // 新建未保存时留空，提示先保存为预设。
  const list = Array.isArray(settings.custom_subs) ? settings.custom_subs : [];
  const preset = customSubEditing ? list.find((x) => x.id === customSubEditing) : null;
  const link = preset ? customSubLink(preset.id) : "";
  if (input.value !== link) input.value = link;
  input.placeholder = customSubEditing
    ? "保存修改后链接内容随模块变化"
    : "先勾选模块、起名，点「保存为预设」后生成链接";
}

function renderCustomSubs() {
  if (!$("customSubsBox")) return;
  const mods = customSubModules();
  const known = new Set(mods.map((m) => m.token));
  for (const t of Array.from(customSubPick)) {
    if (!known.has(t)) customSubPick.delete(t);
  }
  const listEl = $("customSubModules");
  if (listEl) {
    const sig = JSON.stringify([mods.map((m) => [m.token, m.name, m.collected]), Array.from(customSubPick).sort()]);
    if (sig !== customSubModSig || !listEl.childElementCount) {
      customSubModSig = sig;
      listEl.innerHTML = mods.map((m) => {
        const checked = customSubPick.has(m.token);
        const tip = m.collected ? m.name : "采集已关闭：全量更新后这个模块没有数据，先打开模块开关并更新一次";
        return `<label class="custom-sub-module${m.collected ? "" : " is-off"}" title="${esc(tip)}">`
          + `<input type="checkbox" class="custom-sub-mod-check" data-token="${esc(m.token)}"${checked ? " checked" : ""}>`
          + `<span>${esc(m.name)}</span>`
          + (m.collected ? "" : "<em>未采集</em>")
          + "</label>";
      }).join("") || '<p class="hint">还没有可用模块，先更新一次数据。</p>';
    }
  }
  if ($("btnCustomSubSave")) {
    $("btnCustomSubSave").textContent = customSubEditing ? "保存修改" : "保存为预设";
  }
  if ($("btnCustomSubReset")) $("btnCustomSubReset").hidden = !customSubEditing;
  updateCustomSubPreview();
  renderCustomSubPresets();
}

function renderCustomSubPresets() {
  const box = $("customSubList");
  if (!box) return;
  const list = Array.isArray(settings.custom_subs) ? settings.custom_subs : [];
  const sig = JSON.stringify([list, base()]);
  if (sig === customSubPresetSig && box.dataset.ready === "1") return;
  customSubPresetSig = sig;
  box.dataset.ready = "1";
  if (!list.length) {
    box.innerHTML = '<p class="hint">还没有保存预设。勾选模块、起个名字点「保存为预设」，之后直接复制链接即可。</p>';
    return;
  }
  box.innerHTML = list.map((p) => {
    const link = customSubLink(p.id);
    const chips = (p.mods || []).map((t) => `<span class="builtin-chip">${esc(customSubModName(t))}</span>`).join("");
    return `<div class="custom-sub-item" data-id="${esc(p.id)}">`
      + `<div class="custom-sub-item-head"><b>${esc(p.name)}</b>`
      + `<span class="custom-sub-actions">`
      + `<button class="btn" type="button" data-sub-edit="${esc(p.id)}">编辑</button>`
      + `<button class="btn" type="button" data-sub-del="${esc(p.id)}">删除</button>`
      + `</span></div>`
      + (chips ? `<div class="custom-sub-chips">${chips}</div>` : "")
      + `<div class="url-row"><span class="tag">M3U</span>`
      + `<input readonly value="${esc(link)}" title="自选订阅地址">`
      + `<button class="btn" type="button" data-sub-copy="${esc(p.id)}">复制</button>`
      + `</div></div>`;
  }).join("");
}

async function saveCustomSubs(list, okText) {
  try {
    const r = await fetch("api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ custom_subs: list }),
    });
    const d = await r.json();
    if (d.error) throw new Error(d.error);
    settings = d.settings || settings;
    customSubPresetSig = "";
    customSubNote(okText || "已保存");
    renderCustomSubs();
  } catch (e) {
    customSubNote(`保存失败：${e.message}`, true);
  }
}

async function saveCustomSubPreset() {
  const name = String($("customSubName")?.value || "").trim();
  const mods = Array.from(customSubPick);
  if (!mods.length) {
    customSubNote("先勾选至少一个模块", true);
    return;
  }
  if (!name) {
    customSubNote("先给这组起个名字（如：只看少儿）", true);
    return;
  }
  const list = (Array.isArray(settings.custom_subs) ? settings.custom_subs : []).map((x) => ({ ...x }));
  if (customSubEditing) {
    const idx = list.findIndex((x) => x.id === customSubEditing);
    if (idx >= 0) list[idx] = { ...list[idx], name, mods };
    else list.push({ id: newCustomSubId(), name, mods });
  } else {
    if (list.some((x) => x.name === name)) {
      customSubNote("已有同名预设，换个名字，或点它旁边的「编辑」", true);
      return;
    }
    if (list.length >= 20) {
      customSubNote("最多保存 20 组预设", true);
      return;
    }
    list.push({ id: newCustomSubId(), name, mods });
  }
  const wasEditing = !!customSubEditing;
  await saveCustomSubs(list, wasEditing ? `已更新预设「${name}」` : `已保存预设「${name}」，可直接复制链接`);
  customSubEditing = "";
  if ($("customSubName")) $("customSubName").value = "";
  renderCustomSubs();
}

function resetCustomSubEditor() {
  customSubEditing = "";
  customSubPick = new Set();
  if ($("customSubName")) $("customSubName").value = "";
  customSubModSig = "";
  customSubNote("");
  renderCustomSubs();
}

async function submitCustom() {
  const name = $("customName").value.trim();
  const url = $("customUrl").value.trim();
  const lines = $("customLines").value.trim();
  if (!name) {
    customNote("先给这个源起个名字——它会成为订阅里的分组名", true);
    return;
  }
  if (!url && !lines) {
    customNote("地址和逐行内容至少填一个", true);
    return;
  }
  const payload = {
    name,
    url,
    lines,
    mode: $("customMode").value,
    ua: $("customUa").value.trim(),
    enabled: true,
  };
  if (editingCustomId) {
    if (customSources.some((x) => x.id !== editingCustomId && x.name === name)) {
      customNote(`已经有一个叫「${name}」的源了，换个名字`, true);
      return;
    }
    const list = customSources.map((x) => (x.id === editingCustomId ? { ...x, ...payload } : x));
    await saveCustomSources(list, `已保存「${name}」`);
    resetCustomForm(true);
    return;
  }
  if (customSources.some((x) => x.name === name)) {
    customNote(`已经有一个叫「${name}」的源了，换个名字，或者点它的「编辑」`, true);
    return;
  }
  await saveCustomSources(customSources.concat([payload]), `已添加「${name}」`);
  resetCustomForm(true);
}

async function testCustom() {
  const url = $("customUrl").value.trim();
  if (!url) {
    customNote("先填一个列表 / 流地址再测试（逐行手填的不发请求，直接添加即可）", true);
    return;
  }
  const btn = $("btnCustomTest");
  btn.disabled = true;
  customNote("正在取这个地址…");
  try {
    const r = await fetch("api/custom_sources/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        url,
        ua: $("customUa").value.trim(),
        mode: $("customMode").value,
      }),
    });
    const d = await r.json();
    if (!d.ok) throw new Error(d.error || "取不到内容");
    if (d.kind === "playlist") {
      const sample = (d.sample || []).join("、");
      customNote(
        `能取到：${d.channels} 个台（直连 ${d.direct} 条，经 NAS 转发 ${d.relay} 条）`
        + (sample ? `；例如：${sample}` : "")
      );
    } else if (d.kind === "raw") {
      customNote("能取到：这是一条裸流（TS）。会原样写进订阅、由播放器直连，电视端能播，网页预览播不了。");
    } else {
      customNote("能取到内容，但看不出是列表还是裸流。先按「自动识别」添加，播不了再改成「强制直连」。");
    }
  } catch (e) {
    customNote(`测试失败：${e.message}`, true);
  } finally {
    btn.disabled = false;
  }
}

async function refresh() {
  await loadStatus();
  await loadChannels();
}

// 手动点「刷新」：整页白闪一下 + 按钮变成「刷新中…」，让人知道确实重新拉过数据。
// 后台每 5 秒的自动轮询还走 refresh()，不会闪。
let manualRefreshing = false;
function flashRefresh() {
  const body = document.body;
  body.classList.remove("is-refresh-flash");
  void body.offsetWidth; // 强制重排，连点也能重新触发动画
  body.classList.add("is-refresh-flash");
  clearTimeout(flashRefresh._t);
  flashRefresh._t = setTimeout(() => body.classList.remove("is-refresh-flash"), 480);
}

async function manualRefresh() {
  const btn = $("btnRefresh");
  if (manualRefreshing) return;
  manualRefreshing = true;
  const label = btn ? btn.textContent : "";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "刷新中…";
  }
  flashRefresh();
  try {
    await refresh();
  } catch (e) {
    // 拉取失败由 loadStatus 自己显示，这里不重复报错
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = label;
    }
    manualRefreshing = false;
  }
}

document.addEventListener("DOMContentLoaded", () => {
  fillUrls();
  syncTopbarHeight();
  // 刷新页面时保留上次待的分区（地址栏 #channels 这种）
  setView(location.hash.slice(1) || "status", false);
  refresh();
  setInterval(refresh, 5000);

  document.querySelectorAll(".nav-item").forEach((el) => {
    el.addEventListener("click", () => setView(el.dataset.view));
  });
  document.querySelectorAll("[data-goto]").forEach((el) => {
    el.addEventListener("click", () => setView(el.dataset.goto));
  });
  window.addEventListener("hashchange", () => setView(location.hash.slice(1), false));
  window.addEventListener("resize", syncTopbarHeight);
  // 字体加载完、版本号/检查更新结论写进顶栏后，高度还会变一点，补一次校准
  setTimeout(syncTopbarHeight, 300);

  $("btnUpdate").addEventListener("click", triggerUpdate);
  $("btnRefresh").addEventListener("click", manualRefresh);
  $("btnCheckUpdate").addEventListener("click", checkUpdate);
  $("btnSaveSettings").addEventListener("click", () => saveSettings());
  if ($("btnSaveSettingsUpdate")) {
    $("btnSaveSettingsUpdate").addEventListener("click", () => saveSettings("btnSaveSettingsUpdate", "settingsNote"));
  }
  if ($("btnRegionSave")) $("btnRegionSave").addEventListener("click", () => saveSettings("btnRegionSave", "regionSaveNote"));
  if ($("btnMiguSave")) $("btnMiguSave").addEventListener("click", () => saveSettings("btnMiguSave", "miguNote"));
  if ($("btnIpModeSave")) $("btnIpModeSave").addEventListener("click", () => saveSettings("btnIpModeSave", "ipModeNote"));
  if ($("btnYspSave")) $("btnYspSave").addEventListener("click", () => saveSettings("btnYspSave", "yspNote"));
  if ($("btnPesSave")) $("btnPesSave").addEventListener("click", () => saveSettings("btnPesSave", "pesNote"));
  if ($("btnModuleSave")) $("btnModuleSave").addEventListener("click", () => saveSettings("btnModuleSave", "moduleNote"));
  // 飞牛台标开关：勾上就立刻存，不再要求去点「保存配置」——它是这一栏的独立
  // 开关，用户不会想到还要跑到上面点保存；只提交这一项，不碰别的表单控件。
  if ($("setFlyLogo")) {
    $("setFlyLogo").addEventListener("change", async () => {
      const box = $("setFlyLogo");
      const on = box.checked;
      const note = $("flyLogoNote");
      const say = (text, cls) => {
        if (!note) return;
        note.hidden = false;
        note.className = cls || "hint";
        note.textContent = text;
      };
      if ($("flyLogoDetail")) $("flyLogoDetail").hidden = !on;
      box.disabled = true;
      flyLogoSaving = true;
      say("正在保存…");
      try {
        const r = await fetch("api/settings", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ fly_logo: on }),
        });
        const d = await r.json();
        if (d.error) throw new Error(d.error);
        flyLogoSavedAt = Date.now();
        if (!on) {
          note.hidden = true;
          return;
        }
        const st = d.remote_logos || {};
        say(`已保存。正在后台准备台标：已有 ${Number(st.ready || 0)} 个可用，`
            + `${Number(st.pending || 0)} 个在验证，验证完刷新一次订阅即可。`);
      } catch (err) {
        // 没存上就把勾恢复原样，别让人以为已经开了
        box.checked = !on;
        if ($("flyLogoDetail")) $("flyLogoDetail").hidden = !box.checked;
        say((on ? "没能打开：" : "没能关闭：") + (err && err.message ? err.message : err));
      } finally {
        flyLogoSaving = false;
        box.disabled = false;
      }
    });
  }
  // 换台预热开关：和飞牛台标一样勾选即存，只提交这一项，不改别的表单控件。
  // 改完服务端立刻重算「下一个央视频台」映射，订阅地址下次刷新即按新值走。
  if ($("setWarmNext")) {
    $("setWarmNext").addEventListener("change", async () => {
      const box = $("setWarmNext");
      const on = box.checked;
      const note = $("warmNextNote");
      const say = (text, cls) => {
        if (!note) return;
        note.hidden = false;
        note.className = cls || "hint";
        note.textContent = text;
      };
      if ($("warmNextDetail")) $("warmNextDetail").hidden = !on;
      box.disabled = true;
      warmNextSaving = true;
      say("正在保存…");
      try {
        const r = await fetch("api/settings", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ warm_next: on }),
        });
        const d = await r.json();
        if (d.error) throw new Error(d.error);
        warmNextSavedAt = Date.now();
        say(on ? "已开启：换到下一个央视频台会提前取好清单。"
                : "已关闭：不再预热，节省上游请求。");
      } catch (err) {
        // 没存上就把勾恢复原样
        box.checked = !on;
        if ($("warmNextDetail")) $("warmNextDetail").hidden = !box.checked;
        say((on ? "没能打开：" : "没能关闭：") + (err && err.message ? err.message : err));
      } finally {
        warmNextSaving = false;
        box.disabled = false;
      }
    });
  }
  if ($("btnCustomAdd")) $("btnCustomAdd").addEventListener("click", submitCustom);
  if ($("btnCustomTest")) $("btnCustomTest").addEventListener("click", testCustom);
  if ($("btnCustomCancel")) $("btnCustomCancel").addEventListener("click", () => resetCustomForm());
  if ($("customSourcesBox")) {
    // 展开时才去拉：既不拖慢首屏，也不让"别人刚改过的"显示成旧的
    $("customSourcesBox").addEventListener("toggle", () => {
      if ($("customSourcesBox").open) loadCustomSources();
    });
  }
  loadCustomSources();
  // 自选订阅：勾选 / 保存 / 编辑 / 删除 / 复制
  if ($("btnCustomSubSave")) $("btnCustomSubSave").addEventListener("click", saveCustomSubPreset);
  if ($("btnCustomSubReset")) $("btnCustomSubReset").addEventListener("click", resetCustomSubEditor);
  if ($("customSubModules")) {
    $("customSubModules").addEventListener("change", (e) => {
      const cb = e.target.closest(".custom-sub-mod-check");
      if (!cb) return;
      if (cb.checked) customSubPick.add(cb.dataset.token);
      else customSubPick.delete(cb.dataset.token);
      customSubNote("");
      updateCustomSubPreview();
    });
  }
  if ($("customSubList")) {
    $("customSubList").addEventListener("click", async (e) => {
      const list = Array.isArray(settings.custom_subs) ? settings.custom_subs : [];
      const copyBtn = e.target.closest("[data-sub-copy]");
      if (copyBtn) {
        const p = list.find((x) => x.id === copyBtn.dataset.subCopy);
        const input = copyBtn.closest(".url-row")?.querySelector("input");
        if (!p || !input) return;
        try {
          await navigator.clipboard.writeText(customSubLink(p.id));
        } catch {
          input.select();
          document.execCommand("copy");
        }
        const old = copyBtn.textContent;
        copyBtn.textContent = "已复制";
        setTimeout(() => { copyBtn.textContent = old; }, 1200);
        return;
      }
      const editBtn = e.target.closest("[data-sub-edit]");
      if (editBtn) {
        const p = list.find((x) => x.id === editBtn.dataset.subEdit);
        if (!p) return;
        customSubEditing = p.id;
        customSubPick = new Set(p.mods || []);
        if ($("customSubName")) $("customSubName").value = p.name || "";
        customSubModSig = "";
        customSubNote(`正在编辑预设「${p.name}」，改完点「保存修改」`);
        renderCustomSubs();
        if ($("customSubEditor")) $("customSubEditor").scrollIntoView({ block: "nearest" });
        return;
      }
      const delBtn = e.target.closest("[data-sub-del]");
      if (delBtn) {
        const p = list.find((x) => x.id === delBtn.dataset.subDel);
        if (!p) return;
        if (!window.confirm(`删除自选订阅预设「${p.name}」？删除后这条链接立即失效，已经复制出去的也会打不开。`)) return;
        if (customSubEditing === p.id) {
          customSubEditing = "";
          if ($("customSubName")) $("customSubName").value = "";
        }
        await saveCustomSubs(list.filter((x) => x.id !== p.id), `已删除预设「${p.name}」，它的订阅链接已失效`);
      }
    });
  }
  // 模块开关是动态渲染的，用事件委托标脏，避免被轮询覆盖
  if ($("moduleList")) $("moduleList").addEventListener("change", () => { settingsDirty = true; });
  // 内置模块卡片：点「配置 ›」打开该模块的独立弹窗；开关变化标脏。
  // 动态渲染，用事件委托绑在容器上。
  if ($("builtinModules")) {
    $("builtinModules").addEventListener("click", (e) => {
      const updBtn = e.target.closest("[data-update]");
      if (updBtn) {
        if (!updBtn.disabled) updateOneModule(updBtn.dataset.update);
        return;
      }
      const cfgBtn = e.target.closest("[data-config]");
      if (!cfgBtn) return;
      const card = cfgBtn.closest(".builtin-module");
      if (card) openModuleModal(card.dataset.module || cfgBtn.dataset.config);
    });
    $("builtinModules").addEventListener("change", (e) => {
      settingsDirty = true;
      if (e.target && e.target.id === "kidsEnabled") {
        const row = document.querySelector(".kids-cartoon-row");
        if (row) row.hidden = !e.target.checked;
      }
    });
    // 卡片右上角 ⠿ 把手：按住拖动调整模块顺序，松手即保存
    bindModuleDrag($("builtinModules"));
  }
  if ($("btnResetModuleOrder")) {
    $("btnResetModuleOrder").addEventListener("click", async () => {
      setModuleOrderNote("正在恢复默认顺序…");
      const ok = await saveModuleOrder([], "已恢复默认顺序。");
      if (ok && settings) fillSettings(settings);
    });
  }
  if ($("btnModuleModalClose")) $("btnModuleModalClose").addEventListener("click", closeModuleModal);
  if ($("moduleModal")) {
    // 点弹窗外的遮罩关闭（点到面板本身不关）
    $("moduleModal").addEventListener("click", (e) => {
      if (e.target === $("moduleModal")) closeModuleModal();
    });
  }
  if ($("btnProbe")) $("btnProbe").addEventListener("click", probeRegion);
  if ($("btnScan")) $("btnScan").addEventListener("click", scanProvince);
  loadRegionOptions().then(() => {
    if (settings && Object.keys(settings).length && !settingsDirty) fillSettings(settings);
  });
  $("search").addEventListener("input", () => renderChannels(cache));
  if ($("showHidden")) $("showHidden").addEventListener("change", () => renderChannels(cache));

  $("channelList").addEventListener("click", (e) => {
    const play = e.target.closest("[data-play]");
    if (play) {
      openPlayer(play.dataset.play, play.dataset.name);
      return;
    }
    const hide = e.target.closest("[data-hide]");
    if (hide) {
      setHidden(hide.dataset.hide, true);
      return;
    }
    const unhide = e.target.closest("[data-unhide]");
    if (unhide) {
      setHidden(unhide.dataset.unhide, false);
      return;
    }
    const pick = e.target.closest("[data-group]");
    if (pick) {
      pickGroup(pick.dataset.group);
      return;
    }
    const back = e.target.closest("[data-unhide-group]");
    if (back) unhideGroup(back.dataset.unhideGroup);
    const group = e.target.closest("[data-hide-group]");
    if (group) hideGroup(group.dataset.hideGroup);
  });
  if ($("btnUnhideAll")) $("btnUnhideAll").addEventListener("click", unhideAll);
  if ($("logFilter")) {
    $("logFilter").addEventListener("change", () => {
      if (lastStatus) renderLogBox(lastStatus);
    });
  }

  $("btnClosePlayer").addEventListener("click", closePlayer);
  $("btnGoLive").addEventListener("click", goLive);
  $("btnCopyLive").addEventListener("click", async () => {
    if (!playerSlug) return;
    const url = absUrl(`live/${encodeURIComponent(playerSlug)}.m3u8`);
    const btn = $("btnCopyLive");
    try {
      await navigator.clipboard.writeText(url);
      btn.textContent = "已复制";
      setTimeout(() => { btn.textContent = "复制地址"; }, 1200);
    } catch (_) {
      window.prompt("复制这个地址：", url);
    }
  });
  $("playerMask").addEventListener("click", (e) => {
    if (e.target === $("playerMask")) closePlayer();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !$("playerMask").hidden) closePlayer();
  });

  // 用户正在改设置时不要被轮询覆盖。
  // setFlyLogo 不在这个列表里：它勾一下就自己存了（见上面的 change 处理），
  // 标脏反而会让整页设置停止跟随刷新。
  ["setPlayMode", "setAutoRegion", "setRegion", "setIsp", "setAutoSwitch", "setYspPlain", "setPublicUrl", "setLogoBase", "setSecret", "setInterval", "setTtl", "setCache", "setEpgSource", "setMiguEnabled", "setMiguUser", "setMiguToken", "setMiguRate", "setMiguH265", "setMiguEdgeDispatch", "setMiguDispatch", "setMiguRefresh"].forEach((id) => {
    const el = $(id);
    if (!el) return;
    // checkbox 用 change，文本框用 input；两边都只是标脏，不改任何东西
    el.addEventListener(el.type === "checkbox" ? "change" : "input", () => {
      settingsDirty = true;
    });
  });
  // 时刻行是动态渲染的：事件委托标脏；「时」填满两位自动跳到「分」；
  // 删除一行后若空了补一行空行；「＋ 添加时刻」追加一行空行并聚焦。
  [["yspTimes", "btnAddYspTime"], ["measureTimes", "btnAddMeasureTime"]].forEach(([id, btnId]) => {
    const box = $(id);
    const add = $(btnId);
    if (add) {
      add.addEventListener("click", () => {
        if (!box) return;
        const rows = box.querySelectorAll(".time-row");
        // 只有一行且还空着：直接用这一行，不再叠一行空的
        const last = rows.length ? rows[rows.length - 1] : null;
        if (last) {
          const hEl = last.querySelector(".time-h");
          const mEl = last.querySelector(".time-m");
          if (hEl && mEl && !hEl.value.trim() && !mEl.value.trim()) { hEl.focus(); return; }
        }
        box.insertAdjacentHTML("beforeend", timeRowHtml("", ""));
        const fresh = box.querySelector(".time-row:last-child .time-h");
        if (fresh) fresh.focus();
        settingsDirty = true;
      });
    }
    if (!box) return;
    box.addEventListener("input", (e) => {
      settingsDirty = true;
      // 只留数字；「时」输满两位自动跳「分」
      const el = e.target;
      if (!el || !el.matches("input.time-h, input.time-m")) return;
      const digits = el.value.replace(/\D/g, "").slice(0, 2);
      if (digits !== el.value) el.value = digits;
      if (el.classList.contains("time-h") && digits.length === 2) {
        const mEl = el.closest(".time-row")?.querySelector(".time-m");
        if (mEl) mEl.focus();
      }
    });
    box.addEventListener("click", (e) => {
      const del = e.target.closest(".time-del");
      if (!del) return;
      const row = del.closest(".time-row");
      if (row) row.remove();
      if (!box.querySelector(".time-row")) box.innerHTML = timeRowHtml("", "");
      settingsDirty = true;
    });
  });

  document.querySelectorAll("[data-copy]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const input = $(btn.dataset.copy);
      const text = input.value;
      try {
        await navigator.clipboard.writeText(text);
        const old = btn.textContent;
        btn.textContent = "已复制";
        setTimeout(() => { btn.textContent = old; }, 1200);
      } catch {
        input.select();
        document.execCommand("copy");
      }
    });
  });
});
