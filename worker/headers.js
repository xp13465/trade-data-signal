// Workers Static Assets: Worker 接管 response headers，实现 last-wins 覆盖 + 缓存分层。
// run_worker_first=true 时 _headers 文件不生效，所有 headers 在此统一设置。
// 部署：push main 后 Cloudflare Builds 跑 wrangler deploy，内置 esbuild 自动 bundle 本文件。

// 安全头（原 _headers /* 块内容，对非 HTML 响应浏览器自动忽略，无副作用）
// 订阅接口 handler（C 方案 2026-07-24：/api/* 路由分发到此，KV 存储+密码认证）
import subscribeHandler from './subscribe.js';
// OAuth 接口 handler（2026-08-03：/api/auth/* 分发到此，Web Crypto HMAC session + KV users）
import authHandler from './auth.js';
// 统一数据查询 API handler（2026-08-17：/api/data/* 分发到此，KV api_key + 限流 + 计量）
import dataQueryHandler from './dataQuery.js';
// AI 每日速递订阅服务 handler（2026-08-17：/api/subscribe/register|unregister|status|recipients 分发到此）
// 与 subscribe.js（信号订阅）路径前缀相同但端点不同，需在本文件先于通用 /api/* 分发判。
import subscriptionServiceHandler from './subscription_service.js';
// 场外基金评分全量查询 handler（#79 方案C 2026-08-22：/api/fund_score 分页/筛选/排序/搜索，
// D1 trade-fund-score 数据源，session 鉴权复用 auth.js，需先于通用 /api/* 分发判）
import fundScoreHandler from './fund_score.js';
// 公募基金筛选器 handler（#266 一期 2026-10-19：/api/fund_screener 全市场筛选，
// D1 trade-fund-score.fund_screener 数据源，同为登录用户特权；需先于通用 /api/* 分发判。
// 与 /api/fund_score 并列、互不影响——原端点行为逐位不动, §23.7 冻结契约）
import fundScreenerHandler from './fund_screener.js';
// #327 前端错误上报 handler（2026-10-31, 纯新增）: /api/err POST 上报 + /api/err/stats GET 查询
// 需先于通用 /api/* 分发判（避免被 subscribe.js 404 吞）。原端点行为逐位不动, §23.7 冻结契约。
import errReportHandler from './err_report.js';
// Operations handlers are lazily initialized so the private knowledge baseline
// does not allocate/freeze its object tree on ordinary business-page requests.

const SECURITY_HEADERS = {
  'Strict-Transport-Security': 'max-age=63072000; includeSubDomains; preload',
  'X-Content-Type-Options': 'nosniff',
  'X-Frame-Options': 'SAMEORIGIN',
  'Referrer-Policy': 'strict-origin-when-cross-origin',
  'Permissions-Policy': 'camera=(), microphone=(), geolocation=(), payment=(), usb=(), accelerometer=(), gyroscope=()',
  // 2026-08-26 补 TradingView 小部件域(首页底部「全球市场热力」): widgets.tradingview-widget.com/s3.tradingview.com(script)
  //   + *.tradingview.com(wss 行情流 connect-src) + www/s.tradingview.com(iframe frame-src)。Report-Only 仅上报不拦截。
  // 2026-09-30 补外部行情数据源 connect-src 白名单(console 消噪, 根治 Report-Only CSP 违规刷屏):
  //   东财 push2*.eastmoney.com(_EM_HOSTS) / 腾讯 proxy.finance.qq.com+ifzq.finance.qq.com(_QQ_HOSTS)
  //   / qt.gtimg.cn / d.10jqka.com.cn / open.er-api.com / api.gold-api.com。
  // 2026-11-29 补 ssd.fx8.store(R2 公开桶直读域):app.js fetchJSON 的 #326 失败阶梯第三腿
  //   (主站整域挂掉时的最后一级)会直连 https://ssd.fx8.store/<key>;白名单缺失时连接被
  //   connect-src 记违规(Report-Only 不拦请求, 但 console 洁净度哨兵判 FAIL 阻断发版)。
  //   ⚠️ 与 static-site/_headers 的 connect-src 必须逐字一致(§22, 两处为同一 CSP 的 worker/回退实现)。
  "Content-Security-Policy-Report-Only": "default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval' https://hm.baidu.com https://zz.bdstatic.com https://push.zhanzhang.baidu.com https://static.cloudflareinsights.com https://widgets.tradingview-widget.com https://s3.tradingview.com; style-src 'self' 'unsafe-inline'; img-src 'self' data: https:; font-src 'self' data:; connect-src 'self' https://ssd.fx8.store https://web.ifzq.gtimg.cn https://hm.baidu.com https://push2delay.eastmoney.com https://push2.eastmoney.com https://2.push2.eastmoney.com https://10.push2.eastmoney.com https://20.push2.eastmoney.com https://proxy.finance.qq.com https://ifzq.finance.qq.com https://qt.gtimg.cn https://d.10jqka.com.cn https://open.er-api.com https://api.gold-api.com https://*.tradingview.com wss://*.tradingview.com; frame-src 'self' https://www.tradingview.com https://s.tradingview.com; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'self'",
};

// 有序规则：第一条匹配的生效（first-match-wins = 精确/具体优先，兜底放最后）。
// pathname 不含 query，故 ?v=xxxx 破缓存参数不影响匹配。
// 缓存分层原则：版本化 JS/CSS 1 年 immutable（靠 ?v= 换 URL 破缓存）；
//   HTML 入口 no-store（CF 边缘+浏览器均不缓存，每次回源拿最新；
//   2026-07-23 修：private/no-cache 实测对 CF Workers Static Assets 无效仍 HIT，
//   升级 no-store 彻底禁止缓存才能根治 index.html 被 CDN 缓存旧版）；
//   实时数据 60s（分钟级刷新）；纯历史 1h（每天收盘才更新）。
const CACHE_RULES = [
  // 1) 版本化静态资源：1 年 immutable（改动靠 ?v= 换 URL 破缓存）
  {
    // ASSETS 全量对齐 scripts/bump_asset_version.py:31（style.min.css/common.min.js/purpose-notes.min.js/
    //   kelly-review-notes.min.js/kelly-reports-content.min.js/app.min.js/lab.min.css/lab.min.js/qr.js/
    //   vendor/echarts.min.js/i18n.js/inline-init.js），均走 ?v= 版本串换 URL 破缓存，1 年 immutable 安全。
    //   manifest.json/changelog.json 固定 URL 不走版本串，不加 immutable（防内容更新缓存滞留）。
    match: p =>
      /^\/((style|lab)\.min\.css|(app|common|lab|purpose-notes|kelly-review-notes|kelly-reports-content)\.min\.js|qr\.js|i18n\.js|inline-init\.js)$/.test(p) ||
      p.startsWith('/vendor/'),
    cc: 'public, max-age=31536000, immutable',
  },
  // 2b) #327 BUILD_ID 收敛: __build.json no-store（CF 边缘+浏览器每次回源拿最新构建 id,
  //     与 HTML 入口同新鲜度, 防 SW/边缘缓存旧 build_id 致前端比对永远一致假象）
  {
    match: p => p === '/__build.json',
    cc: 'no-store, max-age=0',
  },
  // 2) HTML 入口 / feed / trade_sim：no-store 彻底禁止缓存(CF 边缘+浏览器)
  //    private/no-cache 实测均无效(CF Workers Static Assets 仍 HIT 不重验)，
  //    2026-07-23 升级 no-store 根治。HTML 小文件每次回源成本可接受。
  {
    match: p =>
      p === '/' || p === '/index.html' ||
      // 无扩展名导航页 + 同名 .html(2026-11-30 域D P3-2): /guide /about /privacy /trade_sim /databrief
      // 原先落兜底规则(private, no-cache, must-revalidate)、行为不确定; 显式并入 HTML 入口规则,
      // 与 index 同口径 no-store(头部可控, 每次回源最新)。.html 直链同样覆盖。
      /^\/(?:guide|about|privacy|trade_sim|databrief)(?:\.html)?$/.test(p) ||
      /^\/trade_sim_/.test(p) ||
      p === '/data/feed.xml' || p === '/feed.xml',
    cc: 'no-store, max-age=0',
  },
  // 2.5) 盘中高频实时数据(overview/intraday_snapshot): no-store 彻底禁CF edge缓存
  //   根因: max-age=60 时 CF edge 60s窗口内用户命中旧版edge节点看到昨日overview(a_amount=昨日全天值)
  //   强刷Cmd+Shift+R无效(只清浏览器不清CF edge), fetchJSON加?_=Date.now()无效(CF忽略query string仍HIT)
  //   no-store让CF edge不缓存每次回源拿最新, overview 240KB(br后37KB)回源成本可接受(盘中用户量小)
  {
    match: p => p === '/data/overview.json' || p === '/data/intraday_snapshot.json',
    cc: 'no-store, max-age=0',
  },
  // 3) 实时数据 JSON（盘中/每日更新，需分钟级刷新）：60 秒
  //    global-extras-all 含 usdcnh 等实时指标，必须在历史规则前命中，否则会被 -all 匹配到 1h 致滞后。
  //    overview/intraday_snapshot 已拆到规则2.5 no-store（盘中高频更新根治看到旧版）。
  {
    match: p =>
      p === '/data/futures.json' || p === '/data/ad_line.json' ||
      p === '/data/summary.json' ||
      p === '/data/global-extras-all.json' ||
      p === '/data/new_high_low.json' || p === '/data/position.json' ||
      p === '/data/rotation.json' || p === '/data/volume_ratio.json' ||
      p === '/data/ma_alignment.json' || p === '/data/signal_freq.json' ||
      p === '/data/schedule_stats.json' || p === '/data/summary_history.json' ||
      p === '/data/etf_national_team_holders.json' || p === '/data/etf_national_team_quarterly.json' ||
      p.endsWith('-1m.json'),
    cc: 'public, max-age=60',
  },
  // 4) 指数/行业拆分目录：10 分钟（对齐 GitHub Pages sss.sugas.site max-age=600）
  //    deploy 后 CF edge 缓存 1h 致数据滞后，改 600s 与 GH Pages 对齐根治滞后。
  {
    match: p => p.startsWith('/data/index/'),
    cc: 'public, max-age=600',
  },
  // 5a) 盘中要快的小周期 K线(3m/6m/1y)：60 秒
  //     盘中每 15min 推新 a-stock/hk/global/sentiment-{3m,6m,1y}.json，
  //     原 1h 边缘缓存致盘中用户看到 1h 前数据；改 60s 根治盘中延迟。
  //     60s 多回源几次无害(CF 免费额度 100k/天够用)。
  //     注：-1m.json 已由规则3命中 max-age=60，此处不重复。
  {
    match: p => /-(3m|6m|1y)(-\w+)?\.json$/.test(p),
    cc: 'public, max-age=60',
  },
  // 5b) 历史 K线/全量/长周期(3y/5y/all) + 策略实验室 + 行业3y/5y/all-indices：1 小时
  //     这些每天收盘才更新一次，1h 缓存既省回源又保证当日数据最迟 1h 内刷到 CDN。
  {
    match: p =>
      p.startsWith('/data/lab/') ||
      p.startsWith('/data/industry-3y-indices/') ||
      p.startsWith('/data/industry-5y-indices/') ||
      p.startsWith('/data/industry-all-indices/') ||
      /-(3y|5y|all)(-\w+)?\.json$/.test(p),
    cc: 'public, max-age=3600',
  },
  // 6) 兜底：private+每次验证（未知路径不应被 CF 边缘缓存）
  { match: () => true, cc: 'private, no-cache, must-revalidate' },
];

function cacheControlFor(pathname) {
  for (const r of CACHE_RULES) if (r.match(pathname)) return r.cc;
  return 'private, no-cache, must-revalidate';
}

// 同一首屏合同的三份文件统一回源，两个 URL 入口不能各自命中旧副本。
function isBootstrapDataKey(key) {
  return /^data\/(?:overview|boot|signals_today)\.json$/.test(key);
}

// P3-1(2026-11-30,用户已授权): 引导数据 JSON「收盘后窗口」边缘缓存。
// 窗口 = 北京时间(UTC+8) 周六/周日全天, 或工作日 17:00-次日 08:30; 其余时段(含交易日盘中 08:30-17:00)保持 no-store。
// 窗口内 boot/overview/signals_today 统一 max-age=300(300s 上限): 三者是同一首屏合同、
// signals_today 与 overview 是同一份数据的两个消费入口(§22), 必须同时效, 不能只缓存其中一个。
// 数据重传时各上传通道(upload_r2.py all-data/turnover 等)对本次上传 key 调 /api/purge-cache,
// 窗口内最长 5 分钟旧版即被清除; 盘中 no-store 的新鲜度契约不变。
// 注意: 本窗口只影响 Cache-Control 响应头, 不触碰版本串/资源 URL(§24 前端部署防撕裂不受影响)。
const BOOTSTRAP_CLOSED_TTL = 300;
export function isBeijingClosedWindow(nowMs) {
  const t = (nowMs == null ? Date.now() : nowMs) + 8 * 3600 * 1000;
  const d = new Date(t);
  const dow = d.getUTCDay(); // 0=周日 6=周六
  const min = d.getUTCHours() * 60 + d.getUTCMinutes();
  return dow === 0 || dow === 6 || min >= 17 * 60 || min < 8 * 60 + 30;
}
function bootstrapTtl(nowMs) {
  return isBeijingClosedWindow(nowMs) ? BOOTSTRAP_CLOSED_TTL : 0;
}

// /r2/* 代理路由（P0-4 2026-08-08）：R2 binding 直读 + Cache API 边缘缓存 1h。
// 原直链 ssd.fx8.store（R2 public bucket）cf-cache-status DYNAMIC 每次回源 ~1s；
// 改走 Worker 代理后二次请求边缘 HIT ~50ms。R2 key = pathname 去掉 /r2/ 前缀。
// 缓存 key 用 pathname（剥离 ?_=Date.now() cache-bust），让带 query 的请求也命中边缘缓存。
// 所有走 R2 的数据（大range 历史/etf_score/index/industry/lab/public_fund/fund_score/trade_sim）
// 均为收盘后低频更新，1h 边缘缓存安全。
async function r2ProxyHandler(request, env, ctx, url) {
  const key = decodeURIComponent(url.pathname.slice(4)); // 去掉 "/r2/"
  if (!key || key.endsWith('/')) {
    return new Response('Not Found', { status: 404 });
  }
  // NO_CACHE 前缀(#11 fund_nav 2026-08-25)：点开才拉的基金全史净值文件走 no-store，
  //   不查不写 edge cache（同 dataCacheTtl 的 ttl=0 先例，memory edge-cache-ttl-stretch-no-cache）。
  //   动机：每日增量 ~2.4 万 keys、purge ~800 批估 27min 会让 deploy 链 1800s 超时被 kill；
  //   no-store 后 upload-fund-nav 跳过 purge 环节整个省掉，且即使漏传/失败也无旧版残留窗口
  //   （TTL=0 每次回源 R2 拿最新）。单文件 ~26KB 回源成本可接受；基金净值 T+1 晚间入图，
  //   无盘中时效压力，用户点开弹窗才拉属低频访问。etf/ 等其余前缀行为不变。
  //   2026-09-23 桶化：nav_bucket/（256 桶全史净值）与 fund_nav/（旧 per-code 前缀）同数据
  //   同语义，一并 no-store；否则每日上传后 CF 边缘按 max-age=3600 缓存旧桶最长 1h +
  //   upload 跳过 purge → 前端读到旧净值（§22 数据一致性）。
  // Cache API delete 只清执行节点，不能靠上传端的单节点 purge 保证首屏副本新鲜度。
  const noEdgeCache = (isBootstrapDataKey(key) && !isBeijingClosedWindow()) ||
    key.startsWith('fund_nav/') || key.startsWith('nav_bucket/');
  // 1. 边缘缓存命中（key 用 pathname 剥离 query，?_=Date.now() 不影响命中；noEdgeCache 跳过）
  const cacheKey = new Request(url.origin + url.pathname);
  if (!noEdgeCache) {
    const cached = await caches.default.match(cacheKey);
    if (cached) {
      // 2026-08-11 补: 旧缓存响应(ACAO 部署前写入)可能缺 ACAO 头, 返回前补上, 根治"部署改头后 1h 内旧缓存缺 ACAO 备站跨域挂"
      const h = new Headers(cached.headers);
      h.set('Access-Control-Allow-Origin', '*');
      // encodeBody:'manual' 只是防御(2026-12-02 方案 B 后此处的语义已变, 别再按旧注释理解):
      // 新写入的缓存条目永远是「明文、无 content-encoding」——冷路径已把 gzip 解开再缓存(见下方方案 B 注释),
      // 明文响应 'automatic' 也不会二次压缩, 所以这一步不影响新条目。
      // 仍然保留 'manual' 有两个理由: ①历史旧缓存可能是「gzip 字节 + content-encoding 头」形态(上一版 1f3a45880),
      // 'manual' 让它们原样透传, 不会被 'automatic' 按 CE 头再压一次(否则双重编码);
      // ②防未来有人在冷路径把编码字节重新写进缓存时, 这条老防线静默消失。
      // Cloudflare 文档原话: "Workers have to compress data according to the content-encoding header when
      // transmitting, to serve data that is already compressed, this property has to be set to 'manual'"。
      return new Response(cached.body, { status: cached.status, statusText: cached.statusText, headers: h, encodeBody: 'manual' });
    }
  }
  // 2. R2 读取
  let object;
  try {
    object = await env.R2_BUCKET.get(key);
  } catch (e) {
    return new Response('R2 read error: ' + (e && e.message), { status: 502 });
  }
  if (!object) return new Response('Not Found', { status: 404 });
  // 3. 构造响应（边缘缓存 1h）
  // 2026-08-11 方案A：加 ACAO:* ——备站(GH Pages/MaoziYun)跨域直读主站 /r2/ 走势图(如 -all.json)，修复 CORS 阻断缺口
  const headers = new Headers();
  object.writeHttpMetadata(headers);
  headers.set('etag', object.httpEtag);
  headers.set('Cache-Control', noEdgeCache ? 'no-store, max-age=0'
    : (isBootstrapDataKey(key) ? `public, max-age=${BOOTSTRAP_CLOSED_TTL}` : 'public, max-age=3600'));
  headers.set('Access-Control-Allow-Origin', '*');
  for (const [k, v] of Object.entries(SECURITY_HEADERS)) headers.set(k, v);
  // R2 对象自带 contentEncoding 时的处理（方案 B，2026-12-02 替换 12-01 的 CE 透传）：
  //   背景：R2 里部分对象是预压缩 gzip 字节（上传时设了 httpMetadata.contentEncoding='gzip'）。
  //   上一版（1f3a45880）直接透传 content-encoding + encodeBody:'manual'，冷 MISS 正确；
  //   但 CF 缓存 HIT 往返只保留 body 字节、把 content-encoding 丢了 ⇒ 边缘按客户端 Accept-Encoding
  //   再压一次 ⇒ 客户端收到 br(gzip)，res.json() 解析失败（根因报告 /tmp/rca-gzip-hit.md）。
  //   结论：不能依赖 content-encoding 在 CF 缓存里存活。
  //   方案 B：Worker 全程不输出 content-encoding —— 冷路径把 gzip 解开、缓存明文，命中时原样返回，
  //   由 CF 边缘按客户端 Accept-Encoding 压缩。响应其余头（cache-control/CORS/安全头）照旧。
  //   ⚠️ 因此「缓存条目永远是明文、无 CE」，HIT 分支的 encodeBody:'manual' 只是防御，不是透传预压缩字节。
  const enc = object.httpMetadata && object.httpMetadata.contentEncoding;
  const encLower = enc ? String(enc).toLowerCase() : '';
  let body = object.body;
  let cacheable = !noEdgeCache;
  if (encLower === 'gzip') {
    // 解压响应体：DecompressionStream('gzip') 把预压缩字节还原成明文。
    // 删除 content-encoding：响应已是明文，留着会让 CF/浏览器误解码。
    // 删除 etag：R2 的 httpEtag 按「压缩字节」计算，体变了强 ETag 已失效，留着会让客户端拿到错误的校验值。
    body = object.body.pipeThrough(new DecompressionStream('gzip'));
    headers.delete('content-encoding');
    headers.delete('etag');
  } else if (encLower) {
    // 方案 C 止血：br/zstd 等编码——当前 Workers 运行时没有对应的 DecompressionStream，Worker 内解不开。
    // 不缓存这类对象（不缓存就不会踩「CF 缓存往返丢 CE ⇒ 双重编码」），每次回源 R2 原样透传：
    // 头保留 CE，encodeBody:'manual' 防 Worker 层按 CE 再压一次。
    // 代价是这类对象无边缘缓存，但当前数据产物只会是 gzip 或无编码，属兜底路径。
    headers.set('content-encoding', enc);
    headers.set('Cache-Control', 'no-store, max-age=0');
    cacheable = false;
  }
  const response = new Response(body, { headers, encodeBody: 'manual' });
  // 4. 写边缘缓存（后台，不阻塞响应；noEdgeCache / 非 gzip 编码对象跳过）
  //    写的是与返回同一份头：gzip 分支此时该头已无 content-encoding ⇒ 缓存的就是明文；命中时原样返回。
  if (cacheable) ctx.waitUntil(caches.default.put(cacheKey, response.clone()));
  return response;
}

// /data/*.json -> R2 rewrite（阶段2 2026-08-08）：数据层全走 R2 binding，前端 URL 0 改动。
// 截获 /data/*.json 请求，R2 key = pathname.slice(1)（如 "data/overview.json"）。
// R2 404 回退 ASSETS（静态文件兜底，如 fund_score_top.json R2 key 在 fund_score/ 前缀）。
// Cache API 边缘缓存 + 分层 TTL + /api/purge-cache 主动清除（上传新数据后调）。
// 和 /r2/ 代理区分：/data/ 是前端原生 URL rewrite（0 改动），/r2/ 保留给大 range 直链。
export function dataCacheTtl(pathname, nowMs) {
  // P3-1: 引导数据 JSON 按收盘后窗口给 300s, 盘中 0(no-store); 其余规则不变。
  if (isBootstrapDataKey(decodeURIComponent(pathname.slice(1)))) return bootstrapTtl(nowMs);
  // NO_CACHE(ttl=0)：盘中高频关键文件，不查不写 edge cache，每次回源 R2。
  //   根治 R2 迁移后 PURGE_SECRET 手动部署丢失致 edge cache 旧版(max-age=14400)4h 残留事故(2026-08-09)：
  //   overview/intraday_snapshot/board_etf_map 是数据一致性核心文件，stale 不可接受。
  //   ttl=0 时 dataRewriteHandler 跳过 caches.default.match/put，即使 purge 失败也不留旧版。
  //   代价 ~50ms R2 回源/次，盘中用户量小可接受。
  //   2026-08-16 补 daily_brief(+_history)：每日 AI 预测，20:40 更新 + 手动重跑要立即生效，
  //   此前落 LOW_FREQ 3600s 且旧 worker 无 purge endpoint 致 edge 缓存旧版 4h(max-age=14400)残留(2026-08-14 重跑用户仍见旧版)。
  //   2026-08-16 再补 signal_kelly_* / overfit_monitor / news_digest / signal_stats：均属「重跑后立即看」的
  //   回测/监控/速递类文件，CF 会把 MED 600s 实际拉长成 4h(max-age=14400)edge 残留，用户重跑后仍见旧版。
  //   stale 不可接受，与 overview 同属数据一致性核心(memory 同源事故)。
  //   2026-10-17 补 signals_today：C3 拆产物（boot 内嵌副本去掉 signals_today，独立成 /data/signals_today.json）。
  //   它与 overview.json 是同一份 signals_today 的两个消费入口 ⇒ 必须同新鲜度，否则首页信号卡（读 signals_today.json）
  //   与其它展示位（读 overview.json）会出现 §22 不一致；故与 overview 同列 ttl=0。
  if (/^\/data\/(?:intraday_snapshot|board_etf_map|daily_brief|daily_brief_history|signal_kelly_backtest|signal_kelly_trades|news_digest|signal_stats|signal_kelly_trades_intraday|signal_kelly_backtest_intraday)\.json$/.test(pathname)) return 0;
  // MED_FREQ 600s：AI 监控卡走势图数据(overfit_monitor 主文件 + _ext K档扩展, B拆分 2026-08-24)。
  //   【沿革/前提修正, 防后人困惑】2026-08-16 曾把 overfit_monitor 归入上面 NO_CACHE(ttl=0)：当时该文件
  //   <1MB 且 purge 链路缺失，「重跑立即看」只能靠 no-store 保证(memory edge-cache-ttl-stretch-no-cache)。
  //   2026-08-23 T3-2 加 by_k×4+filtered_by_k×4 八 bank 后膨胀到 27.8MB，no-store 代价=用户每次刷新
  //   全量下载 3~11s(调研 docs/perf/ai-monitor-chart-slow-research.md §2.2 实测)。2026-08-24 提速组合：
  //   A 去 indent(26.6→9.7MB)+B 主/ext 拆分(主文件只留默认首屏渲染所需)+C 本条挪 MED 600s。
  //   「重跑立即看」改由 purge 补偿保证：upload_r2.py upload-data-large 上传后对 overfit_monitor*.json
  //   调 /api/purge-cache(cache_prefix="/", 清本路由 edge cache)，边缘立即失效无旧版窗口——
  //   当年 4h 残留事故的真正根因是 purge 缺失而非缓存层本身。该文件盘后 21:40 每日打点一次，
  //   非盘中高频，与 overview 性质不同；600s 内浏览器 HTTP 缓存直接命中零下载。
  if (/^\/data\/overfit_monitor(?:_ext)?\.json$/.test(pathname)) return 600;
  //   2026-08-22 补 signal_kelly_trades_parts/ 分片(recent+tYYYY, 首页模拟回测弹窗): 每日随全量重跑,
  //   同属「重跑后立即看」的回测类文件, stale 不可接受(同 signal_kelly_trades.json 口径)。
  if (pathname.startsWith('/data/signal_kelly_trades_parts/')) return 0;
  // HIGH_FREQ 60s：盘中高频更新（notifications/summary 等；首屏合同已拆到 NO_CACHE）
  // feed.xml（RSS）：收盘后更新，盘中 RSS 阅读器可能轮询，60s 平衡时效与回源成本。
  if (/^\/data\/(?:notifications|summary|summary_history|schedule_stats|alert)\.json$/.test(pathname) || pathname === '/data/feed.xml') return 60;
  // HIGH_FREQ 60s：盘中 15min 更新的 K 线小周期（-1m/-3m/-6m/-1y）
  if (/-(?:1m|3m|6m|1y)\.json$/.test(pathname)) return 60;
  // HIGH_FREQ 60s：其他盘中实时数据
  if (/^\/data\/(?:futures|ad_line|new_high_low|position|rotation|volume_ratio|ma_alignment|signal_freq|etf_national_team_holders|etf_national_team_quarterly|global-extras-all)\.json$/.test(pathname)) return 60;
  // MED_FREQ 600s：每日更新（signal_stats/futures_acc_*/fund_score_top/trade_sim_indices）
  if (/^\/data\/(?:signal_stats|futures_acc_trend|futures_acc_conclusion|fund_score_top|trade_sim_indices)\.json$/.test(pathname)) return 600;
  // LOW_FREQ 3600s：历史低频（收盘后更新一次）
  return 3600;
}

async function dataRewriteHandler(request, env, ctx, url) {
  const pathname = url.pathname;
  const key = decodeURIComponent(pathname.slice(1)); // "/data/overview.json" -> "data/overview.json"
  const ttl = dataCacheTtl(pathname);
  // ttl=0 (HIGH_FREQ 关键文件): 不查不写 edge cache，每次回源 R2，防 PURGE 失败残留旧版(2026-08-09 事故根治)。
  const noEdgeCache = ttl === 0;
  const cc = noEdgeCache ? 'no-store, max-age=0' : `public, max-age=${ttl}`;
  const cacheKey = new Request(url.origin + pathname);
  // 1. 边缘缓存命中（key 用 pathname 剥离 query，?_=Date.now() 不影响命中；noEdgeCache 跳过）
  if (!noEdgeCache) {
    const cached = await caches.default.match(cacheKey);
    if (cached) {
      // 2026-08-11 补（同 r2ProxyHandler）：旧缓存响应可能缺 ACAO 头, 返回前补上, 防"部署改头 1h 内旧缓存缺 ACAO 备站跨域挂"
      const h = new Headers(cached.headers);
      h.set('Access-Control-Allow-Origin', '*');
      // encodeBody:'manual' 只是防御（2026-12-02 方案 B，同 r2ProxyHandler 注释）：
      // 新写入的缓存条目永远是「明文、无 content-encoding」（冷路径已解压后缓存），明文响应不受影响；
      // 保留是为了让「历史旧缓存(gzip 字节 + CE 头)」原样透传不被二次压缩，并防未来改动把编码字节写回缓存。
      return new Response(cached.body, { status: cached.status, statusText: cached.statusText, headers: h, encodeBody: 'manual' });
    }
  }
  // 2. R2 读取，404/错误回退 ASSETS（静态文件兜底）
  let response;
  // 非 gzip 编码对象不写缓存（方案 C 止血，同 r2ProxyHandler）；其余沿用 noEdgeCache 判定。
  let cacheable = !noEdgeCache;
  try {
    const object = await env.R2_BUCKET.get(key);
    if (object) {
      const headers = new Headers();
      object.writeHttpMetadata(headers);
      headers.set('etag', object.httpEtag);
      headers.set('Cache-Control', cc);
      // 2026-08-11 方案A：加 ACAO:* ——备站兜底改走主站 /data/ rewrite 需跨域读，同源请求不受影响
      headers.set('Access-Control-Allow-Origin', '*');
      for (const [k, v] of Object.entries(SECURITY_HEADERS)) headers.set(k, v);
      // 编码处理同 r2ProxyHandler 主路径（方案 B，2026-12-02）：gzip 解开后缓存明文、删 CE 与 etag；
      // br/zstd 等 Worker 解不开 ⇒ 不缓存、原样透传 CE（方案 C 止血）。无 enc 的行为与改前逐位一致。
      const enc = object.httpMetadata && object.httpMetadata.contentEncoding;
      const encLower = enc ? String(enc).toLowerCase() : '';
      let body = object.body;
      if (encLower === 'gzip') {
        body = object.body.pipeThrough(new DecompressionStream('gzip'));
        headers.delete('content-encoding');
        headers.delete('etag');
      } else if (encLower) {
        headers.set('content-encoding', enc);
        headers.set('Cache-Control', 'no-store, max-age=0');
        cacheable = false;
      }
      response = new Response(body, { headers, encodeBody: 'manual' });
    }
  } catch (e) {
    // R2 错误，下面回退 ASSETS
  }
  if (!response) {
    // R2 404 或错误：回退 ASSETS 静态文件（如 fund_score_top.json R2 key 在 fund_score/ 前缀）
    // ASSETS 响应为明文（无预压缩 CE），缓存判定回到 noEdgeCache 原口径。
    cacheable = !noEdgeCache;
    const assetsResponse = await env.ASSETS.fetch(request);
    const headers = new Headers(assetsResponse.headers);
    // #463(2026-12-29) R2 读失败回退 ASSETS 也 404(瞬态故障期的假 404)时, 不再带可缓存
    // Cache-Control——可缓存 404 会被浏览器/中间层按 TTL 存住, R2 恢复后页面 30s 自动刷新
    // 仍命中旧 404, 把瞬态失败放大成「持久空数据」(admin 模拟持仓 12-29 瞬态清空事故)。
    // 对照同族 r2ProxyHandler 的 404/502 响应(不带 Cache-Control): 非 200 回退一律 no-store;
    // ASSETS 真兜到文件的 200 仍按 cc 缓存, 行为不变。边缘缓存(:384)本就只写 200, 不受影响。
    headers.set('Cache-Control', assetsResponse.status === 200 ? cc : 'no-store, max-age=0');
    // 2026-08-11 方案A：ASSETS 回退响应同样加 ACAO:*，保证兜底路径跨域一致
    headers.set('Access-Control-Allow-Origin', '*');
    for (const [k, v] of Object.entries(SECURITY_HEADERS)) headers.set(k, v);
    response = new Response(assetsResponse.body, {
      status: assetsResponse.status,
      statusText: assetsResponse.statusText,
      headers,
    });
  }
  // 3. 写边缘缓存（后台，不阻塞响应；只缓存 200 响应；noEdgeCache / 非 gzip 编码对象跳过）
  //    gzip 分支此处头已无 content-encoding ⇒ 缓存的是明文，命中时原样返回（方案 B）。
  if (response.status === 200 && cacheable) {
    ctx.waitUntil(caches.default.put(cacheKey, response.clone()));
  }
  return response;
}

// POST /api/purge-cache：主动清 CF 边缘缓存（upload_r2.py 上传新数据后调）。
// body: { secret: "xxx", keys: ["/data/overview.json", ...] }
// 遍历 keys 调 caches.default.delete，让前端下次请求回源 R2 拿最新数据。
async function purgeCacheHandler(request, env, url) {
  if (request.method !== 'POST') {
    return new Response('Method Not Allowed', { status: 405 });
  }
  let body;
  try {
    body = await request.json();
  } catch {
    return Response.json({ error: 'Invalid JSON' }, { status: 400 });
  }
  if (!body.secret || body.secret !== env.PURGE_SECRET) {
    return Response.json({ error: 'Forbidden' }, { status: 403 });
  }
  const keys = Array.isArray(body.keys) ? body.keys : [];
  let purged = 0;
  for (const keyPath of keys) {
    const cacheKey = new Request(url.origin + keyPath);
    await caches.default.delete(cacheKey);
    purged++;
  }
  return Response.json({ purged, total: keys.length });
}

export default {
  async scheduled(controller, env, ctx) {
    const { opsScheduled } = await import('./ops.js');
    await opsScheduled(controller, env, ctx);
  },
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (url.pathname.startsWith('/api/ops/')) {
      const { default: opsHandler } = await import('./ops.js');
      return opsHandler(request, env, ctx);
    }
    // /r2/* 路由：R2 对象代理 + Cache API 边缘缓存（P0-4）
    if (url.pathname.startsWith('/r2/')) {
      return r2ProxyHandler(request, env, ctx, url);
    }
    // /api/purge-cache：主动清边缘缓存（阶段2，上传新数据后调）
    if (url.pathname === '/api/purge-cache') {
      return purgeCacheHandler(request, env, url);
    }
    // /api/* 路由分发（生产无 FastAPI：/api/auth/* 与 /api/feedback* -> authHandler 复用 session 认证，其余 /api/* -> subscribeHandler）
    // 2026-08-17 新增 /api/data/*：统一数据查询 API（鉴权/限流/计量），在 subscribeHandler 前判（避免被通用 /api/* 吞）
    if (url.pathname.startsWith('/api/data/')) {
      return dataQueryHandler(request, env);
    }
    // #79 方案C（2026-08-22）：场外基金评分全量分页 API（D1 数据源），通用 /api/* 前判
    if (url.pathname === '/api/fund_score') {
      return fundScoreHandler(request, env);
    }
    // #266 一期：公募基金筛选器（全市场条件筛选，D1 fund_screener），通用 /api/* 前判
    if (url.pathname === '/api/fund_screener') {
      return fundScreenerHandler(request, env);
    }
    // #327: /api/err POST 上报 + /api/err/stats GET 查询（管理员鉴权）
    if (url.pathname === '/api/err' || url.pathname === '/api/err/stats') {
      return errReportHandler(request, env, ctx);
    }
    // 2026-08-17 AI 每日速递订阅服务：/api/subscribe/register|unregister|status|recipients 分发到此
    // 在通用 /api/*（subscribe.js 信号订阅）前判，避免被其 404 吞掉。
    if (url.pathname === '/api/subscribe/register' ||
        url.pathname === '/api/subscribe/unregister' ||
        url.pathname === '/api/subscribe/status' ||
        url.pathname === '/api/subscribe/recipients') {
      return subscriptionServiceHandler(request, env);
    }
    if (url.pathname.startsWith('/api/')) {
      if (url.pathname.startsWith('/api/auth/') || url.pathname.startsWith('/api/feedback')) {
        return authHandler(request, env);
      }
      return subscribeHandler(request, env);
    }
    // /data/*.json + /data/feed.xml -> R2 rewrite（阶段2：数据层全走 R2 binding，前端 URL 0 改动）
    // feed.xml 走 R2（2026-08-10）：RSS 从 git 移出，和其他 data 产物一致，404 回退 ASSETS 兜底。
    if (url.pathname.startsWith('/data/') && (url.pathname.endsWith('.json') || url.pathname === '/data/feed.xml')) {
      return dataRewriteHandler(request, env, ctx, url);
    }
    // /feed.xml -> /data/feed.xml 走 R2（RSS 阅读器兼容 /feed.xml 约定路径）
    // 内部重写（非 301 redirect）后走 dataRewriteHandler（R2 优先 + 404 回退 ASSETS 兜底）。
    // cacheKey 统一为 /data/feed.xml，purge 只需清一个 key。feed.xml 走 R2 不再依赖 git 部署。
    if (url.pathname === '/feed.xml') {
      const feedUrl = new URL('/data/feed.xml', url);
      return dataRewriteHandler(new Request(feedUrl, request), env, ctx, feedUrl);
    }
    const response = await env.ASSETS.fetch(request);
    // 复制原响应 headers（保留 ETag / Content-Type / CF-Cache-Status 等），覆盖 Cache-Control，附加安全头
    const headers = new Headers(response.headers);
    headers.set('Cache-Control', /^\/admin\/ops(?:\.(?:html|js|css))?$/.test(url.pathname)
      ? 'no-store, max-age=0' : cacheControlFor(url.pathname));
    for (const [k, v] of Object.entries(SECURITY_HEADERS)) headers.set(k, v);
    return new Response(response.body, {
      status: response.status,
      statusText: response.statusText,
      headers,
    });
  },
};
