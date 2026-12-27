// === C7 P4 market 融合:公共函数库(common.js) ===
// 从 lab.js 抽出的 10 个 _labCustom* 函数 + 2 个 iid 常量,供 lab tab 自定义分析 + market tab 分数卡共用
// 加载顺序:index.html 中 common.min.js 用 <script defer> 在 app.min.js + lab.min.js 之前加载,执行时 window._labCustom* 已就绪
// 纯函数库,无 IIFE 副作用,无 DOM 依赖
//
// 用法(lab.js / app.js):
//   直接调用 _labCustomScoreCardHTML(...) 等同名函数(本文件末尾挂到 window,且 lab.js 用 var 别名引用)
//   常量 _LAB_CUSTOM_BROAD / _LAB_CUSTOM_SW 同样挂 window

// === #326 B 方案(2026-10-29 用户拍板): 备站数据兜底最后一级 —— R2 自定义域直读 ===
// 背景: 备站(s.sugas.site / sss.sugas.site)的 ./data/* 全被前端主动改写到主站 ss.fx8.store,
//   主站整域不可达时备站正文只剩「加载失败」(实测 394 字)。ssd.fx8.store 是 R2 桶直读域
//   (响应带 access-control-allow-origin:*,无 CF 边缘缓存 cf-cache-status: DYNAMIC),与主站 /r2/ 同一份对象,
//   作为失败阶梯的最后一层 —— 只在主站链路全失败后才打,主站正常时零请求。
// 映射(单一实现,app.js/lab.js/common.js 共用,禁第二份副本防漂移):
//   https://ss.fx8.store/r2/<key>   ⇔ https://ssd.fx8.store/<key>   (同一 R2 key,原样搬)
//   本地 ./data/<rel> / 主站 /data/<rel> ⇔ https://ssd.fx8.store/<_tdsR2KeyForLocal(rel)>
// 返回 null = 无对应腿(外链/API/第三方域名),调用方据此跳过兜底。
window._TDS_SSD_BASE = "https://ssd.fx8.store/";

// === #326 返修 v2(2026-10-29): 本地 ./data/<rel> → 真实 R2 key(显式白名单) ===
// 旧版无脑拼 "data/" + rel,对分类目录全 404;v1 返修改成「其余目录一律同名前缀」,又让真实键带
// data/ 前缀的 news_digest 静默 404(二审实测 ssd/news_digest/_index.json 404 而 data/ 版 200)。
// 本版改为两张显式白名单 + 3 条固定规则,所有条目逐个拿 ssd.fx8.store 只读 GET 实测(2026-10-29):
//   A. 真实键【带】data/ 前缀的目录(实测 <dir>/… 404、data/<dir>/… 200):
//      news_digest / signal_kelly_snapshots / signal_kelly_trades_parts / signal_kelly_trades_sdc_parts
//   B. 真实键【与本地同名】的目录(实测 <dir>/… 200、data/<dir>/… 404):
//      etf / index / industry / lab / nav_bucket / accum_nav / public_fund / fund_score /
//      offshore_fund / trade_sim_data
//   C. 别名: trade_sim/ → trade_sim_data/(本地 data/trade_sim/ 放的是 json;裸 .html 走 /r2/trade_sim/ 原样搬,
//      不经本函数,见 _tdsSsdUrlFor 的 R2 分支)
//   D. 顶层文件(rel 不含 "/") → data/<rel>(实测 data/boot.json、data/public_fund_holdings.json 200)
//   E. 顶层 industry-*.json 与 industry-*-indices/ 目录 → industry/<rel>
//      (实测 data/industry-3m.json 404 / industry/industry-3m.json 200;
//       industry-all-indices/sw_801010.json、industry-5y-indices/…、industry-3y-indices/… 均 200)
//   F. 未知目录默认走 data/ 前缀 —— 与改造前行为完全一致:将来任何新增目录即使漏登记,
//      也不会比改造前更差(改造前就是 data/<rel>);反之若默认同名前缀,真实键带 data/ 的新目录
//      会静默 404 且无报错(news_digest 本次就是这样被漏成 404 的)。
var _TDS_SSD_DATA_PREFIX_DIRS = {
  news_digest: 1,
  signal_kelly_snapshots: 1,
  signal_kelly_trades_parts: 1,
  signal_kelly_trades_sdc_parts: 1
};
var _TDS_SSD_SAME_PREFIX_DIRS = {
  etf: 1, index: 1, industry: 1, lab: 1, nav_bucket: 1, accum_nav: 1,
  public_fund: 1, fund_score: 1, offshore_fund: 1, trade_sim_data: 1
};
window._tdsR2KeyForLocal = function (rel) {
  if (!rel) return null;
  rel = String(rel).replace(/^\/+/, "");
  var i = rel.indexOf("/");
  if (i < 0) return /^industry-/.test(rel) ? "industry/" + rel : "data/" + rel;
  var dir = rel.slice(0, i);
  if (dir === "trade_sim") return "trade_sim_data/" + rel.slice(i + 1);
  if (_TDS_SSD_DATA_PREFIX_DIRS.hasOwnProperty(dir)) return "data/" + rel;
  if (_TDS_SSD_SAME_PREFIX_DIRS.hasOwnProperty(dir)) return rel;
  if (/^industry-/.test(dir)) return "industry/" + rel;
  return "data/" + rel;
};
window._tdsSsdUrlFor = function (u) {
  if (!u || typeof u !== "string") return null;
  var R2 = "https://ss.fx8.store/r2/";
  var MAIN_DATA = "https://ss.fx8.store/data/";
  var k;
  if (u.indexOf(R2) === 0) return window._TDS_SSD_BASE + u.slice(R2.length);
  if (u.indexOf(MAIN_DATA) === 0) {
    k = window._tdsR2KeyForLocal(u.slice(MAIN_DATA.length));
    return k ? window._TDS_SSD_BASE + k : null;
  }
  if (u.indexOf("./data/") === 0) {
    k = window._tdsR2KeyForLocal(u.slice(7));
    return k ? window._TDS_SSD_BASE + k : null;
  }
  if (u.indexOf("/data/") === 0) {
    k = window._tdsR2KeyForLocal(u.slice(6));
    return k ? window._TDS_SSD_BASE + k : null;
  }
  return null;
};
// 会话级「ssd 可用」记忆(毫秒时间戳): 任一文件经 ssd 兜底成功后置 now+90s(返修: 原 10min 过长,
// 主站短暂抖动也会让用户 10 分钟都走 ssd, §22 混源风险), 后续文件优先走 ssd,
// 避免主站整域挂掉时 13 个首屏文件每个都要从头等一遍阶梯。
// 解除条件: ①90s 到期 ②任一次主站请求成功(app.js fetchJSON 里清零) ③主站 boot 预取失败不置闩(index.html)
// 用 || 保留: index.html 的 boot 预取在本文件之前执行, 备站场景可能已置过值(不能覆盖回 0)。
window._tdsSsdPreferredUntil = window._tdsSsdPreferredUntil || 0;

// === 数据陈旧护栏公共工具(#442, 2026-12-26) ===
// 起因: #439 为「场外基金评分兜底(static)数据」写了「数据日期距今超 N 天 → 显著红字」的判定与样式;
//   二批把这个模式铺到 场内ETF评分 / 公募报告期 / ETF走势图 / 凯利快照索引 四处, 判定与展示抽到本文件复用
//   (common.min.js 加载早于 app.min.js / lab.min.js), 避免每个调用点各写一份日期差、各写一份红字 HTML 而漂移。
// 判定口径 = 自然日(正午锚定, 规避时区/夏令时边界): 只表达「这份数据摆在页面上多久没更新」。
// 样式复用 #439 的 .fund-score-stale / .fund-score-stale-banner(单一样式源, 四皮肤对比度已由 style.css 覆盖)。
// 阈值集中本对象(单一事实源, app.js/lab.js 同读, 防两处各写一个数漂移), 每个数都带实测依据:
window._TDS_STALE_DAYS = {
  // 场内ETF评分 etf_score_list_{buy,sell,hold}.json: 每个交易日收盘后生成, 但 payload date 不是生成日——
  //   scripts/export_etf_score_list.py:664-666 的 payload_date 取「第一只成功 ETF 的 alert.date」
  //   (alert 维度末日=T-1; 是按循环顺序取第一只, 不是所有 ETF 的 max),
  //   即生成日 20261105 的 date 20261104(线上实测 2026-11-05T18:52→20261104)。
  //   因此长假回来正常最大 age = 节前最后交易日 2026-02-12(T-1) → 节后首日 2026-02-24 = 12 天;
  //   阈值取 13 = 该 12 天再留 1 天缓冲, 长假不误报、真停更约两周显性告警。
  etfScore: 13,
  // etf/{code}-all.json 走势图: 同交易日夜频, 沿用 12(同上实测依据)。
  etfTrend: 12,
  // 公募基金报告期 summary.report_date: 季报节奏。季报披露窗口=季末+22 天(app/collector/public_fund.py:179),
  //   相邻报告期最大间隔=季长 ~92 天+22 天=114 天(实测 2026-06-30→10-22=114、2026-09-30→2027-01-22=114);
  //   取 120 = 正常节奏留 6 天缓冲, 漏采/停更一整季度才警示。
  publicFundReport: 120,
  // 凯利快照索引 signal_kelly_snapshots/index.json: 每日 05:03 生成(实测线上 114 个快照日日期连续,
  //   113 个相邻间隔全部为 1 天); 取 2 = 容忍 1 次延迟/漏跑, 连续 2 天未生成(差>2 天)视为停更。
  kellySnapshot: 2
};
window._staleDaysSince = function (dateStr) {
  var s = String(dateStr == null ? "" : dateStr).replace(/[^0-9]/g, "");
  if (s.length < 8) return null;
  var y = +s.slice(0, 4), mo = +s.slice(4, 6) - 1, d = +s.slice(6, 8);
  var t = new Date(y, mo, d, 12, 0, 0);
  // 拦截 20260231 这类溢出日期(合法化后会变成 3 月), 以及非法值
  if (isNaN(t.getTime()) || t.getMonth() !== mo || t.getDate() !== d) return null;
  var now = new Date();
  var today = new Date(now.getFullYear(), now.getMonth(), now.getDate(), 12, 0, 0);
  return Math.round((today - t) / 86400000);
};
// ohlc=[[YYYYMMDD,o,h,l,c],...](升/降序都可)→ 最大日期; 空/异常返回 ""(调用点据此 fail-safe 不警示)
window._lastOhlcDate = function (ohlc) {
  if (!Array.isArray(ohlc) || !ohlc.length) return "";
  var max = "";
  for (var i = 0; i < ohlc.length; i++) {
    var v = (ohlc[i] && ohlc[i][0] != null) ? String(ohlc[i][0]) : "";
    if (v > max) max = v;
  }
  return max;
};
// 陈旧红字标签(days=null → 空串, 即日期缺失/非法时零输出); label 由调用点给(过 _t 或中文字面量)
window._staleTagHTML = function (days, label, dateStr) {
  if (days == null) return "";
  // 日期只保留数字/短横(数据源字段, 防属性注入); 可见文案 label 由调用点给(中文字面量或 _t)
  var d = String(dateStr == null ? "" : dateStr).replace(/[^0-9-]/g, "");
  return '<span class="fund-score-stale" role="alert" title="数据日期 ' + d + '，已 ' + days + ' 天未更新">⚠ '
    + String(label == null ? "" : label) + '</span>';
};
// 陈旧红条(days=null → 空串); 用于列表/弹窗顶部显著警示。样式同 #439。
window._staleBannerHTML = function (days, label, dateStr) {
  if (days == null) return "";
  var d = String(dateStr == null ? "" : dateStr).replace(/[^0-9-]/g, "");
  return '<div class="fund-score-stale-banner" role="alert" title="数据日期 ' + d + '，已 ' + days
    + ' 天未更新">⚠ ' + String(label == null ? "" : label) + '</div>';
};

// === 40 个预生成 iid + 中文名(与 app/alert_match.py PREGEN_TARGETS 对齐) ===
var _LAB_CUSTOM_BROAD = [
  { iid: "sh", name: "上证指数" },
  { iid: "sz", name: "深成指" },
  { iid: "sz50", name: "上证50" },
  { iid: "hs300", name: "沪深300" },
  { iid: "csi500", name: "中证500" },
  { iid: "csi1000", name: "中证1000" },
  { iid: "cyb", name: "创业板指" },
  { iid: "kc50", name: "科创50" },
  { iid: "bj50", name: "北证50" },
];
var _LAB_CUSTOM_SW = [
  { iid: "sw_801010", name: "SW 农林牧渔" }, { iid: "sw_801030", name: "SW 基础化工" },
  { iid: "sw_801040", name: "SW 钢铁" }, { iid: "sw_801050", name: "SW 有色金属" },
  { iid: "sw_801080", name: "SW 电子" }, { iid: "sw_801880", name: "SW 汽车" },
  { iid: "sw_801110", name: "SW 家用电器" }, { iid: "sw_801120", name: "SW 食品饮料" },
  { iid: "sw_801130", name: "SW 纺织服饰" }, { iid: "sw_801140", name: "SW 轻工制造" },
  { iid: "sw_801150", name: "SW 医药生物" }, { iid: "sw_801160", name: "SW 公用事业" },
  { iid: "sw_801170", name: "SW 交通运输" }, { iid: "sw_801180", name: "SW 房地产" },
  { iid: "sw_801200", name: "SW 商贸零售" }, { iid: "sw_801210", name: "SW 社会服务" },
  { iid: "sw_801780", name: "SW 银行" }, { iid: "sw_801790", name: "SW 非银金融" },
  { iid: "sw_801230", name: "SW 综合" }, { iid: "sw_801710", name: "SW 建筑材料" },
  { iid: "sw_801720", name: "SW 建筑装饰" }, { iid: "sw_801730", name: "SW 电力设备" },
  { iid: "sw_801890", name: "SW 机械设备" }, { iid: "sw_801740", name: "SW 国防军工" },
  { iid: "sw_801750", name: "SW 计算机" }, { iid: "sw_801760", name: "SW 传媒" },
  { iid: "sw_801770", name: "SW 通信" }, { iid: "sw_801950", name: "SW 煤炭" },
  { iid: "sw_801960", name: "SW 石油石化" }, { iid: "sw_801970", name: "SW 环保" },
  { iid: "sw_801980", name: "SW 美容护理" },
];
// C7 P4 select 扩55:新增红利3+港股3+全球9(与 app/alert_match.py DIV_INDEX_IDS/HK_INDEX_IDS/GLOBAL_INDEX_IDS + app.js _INDEX_NAME_MAP 对齐)
var _LAB_CUSTOM_DIV = [
  { iid: "csi_div", name: "中证红利" },
  { iid: "div_lowvol", name: "红利低波" },
  { iid: "sz_div", name: "深证红利" },
];
var _LAB_CUSTOM_HK = [
  { iid: "hsi", name: "恒生指数" },
  { iid: "hstech", name: "恒生科技" },
  { iid: "hscei", name: "恒生国企" },
];
var _LAB_CUSTOM_GLOBAL = [
  { iid: "us_dji", name: "道琼斯" },
  { iid: "us_ixic", name: "纳斯达克" },
  { iid: "us_spx", name: "标普500" },
  { iid: "us_ndx", name: "纳斯达克100" },
  { iid: "nikkei225", name: "日经225" },
  { iid: "kospi", name: "KOSPI" },
  { iid: "ftse100", name: "富时100" },
  { iid: "dax", name: "德国DAX" },
  { iid: "cac40", name: "法国CAC40" },
];

// 取 lab.min.js 的 ?v= 版本号用于破 alert_analyze_*.json 缓存(与 lab-asset-url meta 同步)
function _labCustomCacheBust() {
  try {
    const meta = document.querySelector('meta[name="lab-asset-url"]');
    if (meta && meta.content) {
      const m = String(meta.content).match(/[?&]v=([0-9a-f]+)/i);
      if (m) return m[1];
    }
  } catch (e) {}
  return Date.now().toString(36);
}

// 等级标签配色(按分值区间)
function _labCustomLevelClass(score, direction) {
  // direction: "high"=高位预警(分越高越危险) / "low"=低位机会(分越高越冷越有机会)
  if (score == null || isNaN(score)) return "lvl-neutral";
  if (direction === "high") {
    return score >= 70 ? "lvl-danger" : score >= 50 ? "lvl-warn" : "lvl-neutral";
  }
  // low: 高分=机会大=绿(好),低分=中性
  return score >= 70 ? "lvl-good" : score >= 50 ? "lvl-warn" : "lvl-neutral";
}

function _labCustomLevelText(level) {
  return level || "中性";
}

// 等级 tooltip(悬浮显示分值区间含义)
function _labCustomLevelTooltip(score, direction) {
  if (score == null || isNaN(score)) return "无数据";
  if (direction === "high") {
    if (score >= 70) return "≥70 过热逢高谨慎";
    if (score >= 50) return "50-70 偏热留意";
    return "<50 暂无过热";
  }
  if (score >= 70) return "≥70 机会显现";
  if (score >= 50) return "50-70 进入低位区";
  return "<50 暂无低位信号";
}

// 默认大白话(human_text 为空时按等级生成)
function _labCustomDefaultHuman(direction, score) {
  if (score == null || isNaN(score)) return "数据不足，无法判断";
  if (direction === "high") {
    if (score >= 70) return "多处指标过热，注意调整风险";
    if (score >= 50) return "部分指标偏热，留意回调风险";
    return "暂无明显过热信号";
  }
  if (score >= 70) return "多处指标低位，机会显现";
  if (score >= 50) return "部分指标进入低位区，关注企稳信号";
  return "暂无低位信号";
}

// 分数卡顶部总判断(基于 high+low 综合给一句话)
function _labCustomScoreSummary(high, low) {
  const hasH = high != null && !isNaN(high);
  const hasL = low != null && !isNaN(low);
  if (!hasH && !hasL) return { text: "➡️ 数据不足，暂无法判断", cls: "sum-neutral" };
  const highHot = hasH && high >= 70;
  const highWarm = hasH && high >= 50 && high < 70;
  const lowOpp = hasL && low >= 70;
  const lowWarm = hasL && low >= 50 && low < 70;
  if (highHot && lowOpp) return { text: "⚠️ 高位过热+低位机会并存，分化严重，谨慎操作", cls: "sum-warn" };
  if (highHot) return { text: "⚠️ 当前偏热，注意调整风险", cls: "sum-danger" };
  if (lowOpp) return { text: "💡 当前偏冷，关注企稳机会", cls: "sum-good" };
  if (highWarm && lowWarm) return { text: "➡️ 当前分化，部分偏热部分偏冷，观望为主", cls: "sum-warn" };
  if (highWarm) return { text: "➡️ 部分指标偏热，留意回调风险", cls: "sum-warn" };
  if (lowWarm) return { text: "➡️ 部分指标进入低位区，关注企稳信号", cls: "sum-good" };
  return { text: "➡️ 当前中性，观望为主", cls: "sum-neutral" };
}

// 分数卡(high 高位预警 + low 低位机会 + adapt 适配信息)
function _labCustomScoreCardHTML(data, alert, humanText) {
  const name = (_INDEX_NAME_MAP[data.target_id] || data.target_name || data.target_id || "");
  const date = alert.date || "";
  const dateStr = date && date.length === 8 ? `${date.slice(0,4)}-${date.slice(4,6)}-${date.slice(6,8)}` : date;
  const high = alert.high, low = alert.low;
  const highLvlCls = _labCustomLevelClass(high, "high");
  const lowLvlCls = _labCustomLevelClass(low, "low");
  const highLvlText = _labCustomLevelText(alert.high_level);
  const lowLvlText = _labCustomLevelText(alert.low_level);
  const highTooltip = _labCustomLevelTooltip(high, "high");
  const lowTooltip = _labCustomLevelTooltip(low, "low");
  const adapt = alert.adapt || {};
  const missing = adapt.missing || [];
  const adaptTxt = `最小维度门槛 ${adapt.min_dims ?? "?"} · 可用 高位${adapt.available_high ?? "?"}/低位${adapt.available_low ?? "?"}` +
    (missing.length ? ` · 缺项 ${missing.length} 个（${missing.join(", ")}）` : " · 无缺项");

  // 大白话前置(优先 human_text，空则按等级生成默认)
  humanText = humanText || {};
  const highHuman = humanText.high || _labCustomDefaultHuman("high", high);
  const lowHuman = humanText.low || _labCustomDefaultHuman("low", low);

  // 顶部总判断(基于 high+low 综合给一句话)
  const summary = _labCustomScoreSummary(high, low);

  // 方案B:仓位分(alert.position = {hands, volatility, label})
  const pos = alert.position || null;
  const posHands = pos ? pos.hands : null;
  const posLabel = pos ? pos.label : "";
  const posVol = pos ? pos.volatility : null;
  const posRow = pos
    ? `<div class="market-position-row">` +
        `<span class="position-badge position-${posHands}">建议仓位 ${posLabel}</span>` +
        `<span class="volatility-text">波动率 ${posVol != null ? posVol.toFixed(2) : "-"}%</span>` +
      `</div>`
    : `<div class="market-position-row"><span class="position-badge position-0">建议仓位 数据不足</span></div>`;

  return `<div class="lab-custom-score-card">` +
    `<div class="lab-custom-score-head">` +
      `<div class="lab-custom-score-title">${name} <span class="lab-custom-score-date">📅 ${dateStr}</span></div>` +
      `<div class="lab-custom-adapt">${adaptTxt}</div>` +
    `</div>` +
    `<div class="lab-custom-score-summary ${summary.cls}">${summary.text}</div>` +
    `<div class="lab-custom-score-grid">` +
      `<div class="lab-custom-score-cell ${highLvlCls}">` +
        `<div class="lab-custom-cell-label">高位预警<span class="lab-custom-cell-sublabel">越高越热，≥70 过热注意调整</span></div>` +
        `<div class="lab-custom-cell-score">${high != null ? high.toFixed(2) : "-"}</div>` +
        `<div class="lab-custom-cell-level" title="${highTooltip}">${highLvlText}</div>` +
        `<div class="lab-custom-cell-desc">分越高越接近过热 · 悬浮看区间含义</div>` +
        `<div class="lab-custom-cell-human">${highHuman}</div>` +
      `</div>` +
      `<div class="lab-custom-score-cell ${lowLvlCls}">` +
        `<div class="lab-custom-cell-label">低位机会<span class="lab-custom-cell-sublabel">越高机会越大，≥70 机会显现</span></div>` +
        `<div class="lab-custom-cell-score">${low != null ? low.toFixed(2) : "-"}</div>` +
        `<div class="lab-custom-cell-level" title="${lowTooltip}">${lowLvlText}</div>` +
        `<div class="lab-custom-cell-desc">分越高越偏冷有机会 · 悬浮看区间含义</div>` +
        `<div class="lab-custom-cell-human">${lowHuman}</div>` +
      `</div>` +
    `</div>` +
    posRow +
  `</div>`;
}

// 8+8 维度表(H1-H8 高位预警 + L1-L8 低位机会)
function _labCustomDimsTableHTML(dimHits, dims, adapt) {
  dimHits = dimHits || {};
  dims = dims || {};
  const adaptMissing = (adapt && adapt.missing) || [];
  // 构造 H1-H8 / L1-L8 顺序表，dim_hits 提供名称/权重/贡献/命中；dims 提供原始 score
  const hitsHighMap = {};
  (dimHits.high || []).forEach((h) => { hitsHighMap[h.k] = h; });
  const hitsLowMap = {};
  (dimHits.low || []).forEach((h) => { hitsLowMap[h.k] = h; });

  function rowHTML(k, side) {
    const hit = side === "high" ? hitsHighMap[k] : hitsLowMap[k];
    const score = dims[k];
    const isMissing = adaptMissing.includes(k) || score == null;
    const name = hit ? hit.name : (isMissing ? "（无数据）" : k);
    if (isMissing && !hit) {
      return `<tr class="lab-custom-dim-row dim-na">` +
        `<td class="dim-k">${k}</td>` +
        `<td class="dim-name">${name}</td>` +
        `<td class="dim-score">-</td>` +
        `<td class="dim-weight">-</td>` +
        `<td class="dim-contrib">-</td>` +
        `<td class="dim-hit">无数据</td>` +
      `</tr>`;
    }
    const hitFlag = hit && hit.hit;
    const hitCls = hitFlag ? (side === "high" ? "hit-high" : "hit-low") : "";
    return `<tr class="lab-custom-dim-row ${hitCls}">` +
      `<td class="dim-k">${k}</td>` +
      `<td class="dim-name">${name}</td>` +
      `<td class="dim-score">${score != null ? Number(score).toFixed(2) : "-"}</td>` +
      `<td class="dim-weight">${hit ? (hit.weight * 100).toFixed(0) + "%" : "-"}</td>` +
      `<td class="dim-contrib">${hit ? hit.contribution.toFixed(2) : "-"}</td>` +
      `<td class="dim-hit">${hitFlag ? "✓ 命中" : "未命中"}</td>` +
    `</tr>`;
  }

  let highRows = "";
  for (let i = 1; i <= 8; i++) highRows += rowHTML("H" + i, "high");
  let lowRows = "";
  for (let i = 1; i <= 8; i++) lowRows += rowHTML("L" + i, "low");

  const head = `<tr><th>维度</th><th>名称</th><th>分值</th><th>权重</th><th>贡献</th><th>命中</th></tr>`;
  return `<div class="lab-custom-dims lab-custom-block-gap">` +
    `<div class="lab-custom-section-title">🔬 8+8 维度拆解（高位预警 H1-H8 + 低位机会 L1-L8）</div>` +
    `<div class="lab-custom-dims-grid">` +
      `<div class="lab-custom-dims-col">` +
        `<div class="lab-custom-dims-col-title danger">高位预警维度（分高=危险）</div>` +
        `<table class="lab-custom-dims-table"><thead>${head}</thead><tbody>${highRows}</tbody></table>` +
      `</div>` +
      `<div class="lab-custom-dims-col">` +
        `<div class="lab-custom-dims-col-title good">低位机会维度（分高=机会）</div>` +
        `<table class="lab-custom-dims-table"><thead>${head}</thead><tbody>${lowRows}</tbody></table>` +
      `</div>` +
    `</div>` +
  `</div>`;
}

// 历史类比 Top3 + 统计 + 人话解读
function _labCustomHistoryHTML(historyAnalogy, humanText) {
  historyAnalogy = historyAnalogy || {};
  humanText = humanText || {};

  function sideHTML(side, label) {
    const ha = historyAnalogy[side];
    if (!ha || !ha.matches || !ha.matches.length) {
      return `<div class="lab-custom-hist-col">` +
        `<div class="lab-custom-hist-col-title">${label}</div>` +
        `<div class="lab-custom-hist-empty">无历史相似时段（样本不足）</div>` +
      `</div>`;
    }
    const stats = ha.stats || {};
    const curDate = ha.cur_date || "";
    const curDateStr = curDate && curDate.length === 8 ? `${curDate.slice(0,4)}-${curDate.slice(4,6)}-${curDate.slice(6,8)}` : curDate;
    const winN = stats.n_total_10d != null ? stats.n_total_10d : "";
    const upN = stats.n_up_10d != null ? stats.n_up_10d : "";
    const downN = stats.n_down_10d != null ? stats.n_down_10d : "";
    const ratioTxt = (upN !== "" && winN !== "" && winN > 0) ? `涨${upN}/跌${downN}/共${winN}` : "";

    const rows = ha.matches.map((m) => {
      const md = m.date || "";
      const mdStr = md && md.length === 8 ? `${md.slice(0,4)}-${md.slice(4,6)}-${md.slice(6,8)}` : md;
      const ret5 = m.forward_returns && m.forward_returns.ret_5d != null ? m.forward_returns.ret_5d : null;
      const ret10 = m.forward_returns && m.forward_returns.ret_10d != null ? m.forward_returns.ret_10d : null;
      const ret20 = m.forward_returns && m.forward_returns.ret_20d != null ? m.forward_returns.ret_20d : null;
      const retCls = (r) => r == null ? "ret-na" : (r >= 0 ? "ret-up" : "ret-down");
      const retStr = (r) => r == null ? "-" : (r >= 0 ? "+" : "") + r.toFixed(2) + "%";
      return `<tr>` +
        `<td class="hist-date">${mdStr}</td>` +
        `<td class="hist-sim">${(m.combined != null ? m.combined * 100 : 0).toFixed(1)}%</td>` +
        `<td class="hist-ret ${retCls(ret5)}">${retStr(ret5)}</td>` +
        `<td class="hist-ret ${retCls(ret10)}">${retStr(ret10)}</td>` +
        `<td class="hist-ret ${retCls(ret20)}">${retStr(ret20)}</td>` +
      `</tr>`;
    }).join("");
    const avg5 = stats.avg_ret_5d, avg10 = stats.avg_ret_10d, avg20 = stats.avg_ret_20d;
    const avgCls = (r) => r == null ? "ret-na" : (r >= 0 ? "ret-up" : "ret-down");
    const avgStr = (r) => r == null ? "-" : (r >= 0 ? "+" : "") + r.toFixed(2) + "%";

    const human = humanText[side] || "";

    return `<div class="lab-custom-hist-col">` +
      `<div class="lab-custom-hist-col-title">${label} <span class="lab-custom-hist-cur">基准日 ${curDateStr} · 样本窗 ${ha.window_days || ""} 日</span></div>` +
      `<div class="lab-custom-hist-stats">` +
        `<span class="hist-stat">平均 <b>5日</b> <span class="${avgCls(avg5)}">${avgStr(avg5)}</span></span>` +
        `<span class="hist-stat">平均 <b>10日</b> <span class="${avgCls(avg10)}">${avgStr(avg10)}</span></span>` +
        `<span class="hist-stat">平均 <b>20日</b> <span class="${avgCls(avg20)}">${avgStr(avg20)}</span></span>` +
        (ratioTxt ? `<span class="hist-stat hist-ratio">10日涨跌比 ${ratioTxt}</span>` : "") +
      `</div>` +
      `<table class="lab-custom-hist-table">` +
        `<thead><tr><th>历史日期</th><th>相似度</th><th>5日涨跌</th><th>10日涨跌</th><th>20日涨跌</th></tr></thead>` +
        `<tbody>${rows}</tbody>` +
      `</table>` +
      (human ? `<div class="lab-custom-human-text">${human}</div>` : "") +
    `</div>`;
  }

  return `<div class="lab-custom-hist lab-custom-block-gap">` +
    `<div class="lab-custom-section-title">📜 历史类比 前3（相似特征时段后续涨跌统计）</div>` +
    `<div class="lab-custom-hist-grid">` +
      sideHTML("high", "高位预警视角") +
      sideHTML("low", "低位机会视角") +
    `</div>` +
  `</div>`;
}

// 数据阈值表(默认折叠)
function _labCustomThresholdsHTML(dataThresholds) {
  dataThresholds = dataThresholds || {};
  function sideRows(side) {
    const arr = dataThresholds[side] || [];
    return arr.map((t) => {
      const valStr = t.value != null ? (Number(t.value).toFixed(2) + (t.unit || "")) : "-";
      const thrStr = t.threshold != null ? (Number(t.threshold).toFixed(2) + (t.unit || "")) : "-";
      const hitCls = t.hit ? (side === "high" ? "hit-high" : "hit-low") : (t.status === "无数据" ? "dim-na" : "");
      return `<tr class="lab-custom-thresh-row ${hitCls}">` +
        `<td class="th-k">${t.k}</td>` +
        `<td class="th-name">${t.name}</td>` +
        `<td class="th-val">${valStr}</td>` +
        `<td class="th-thr">${thrStr}</td>` +
        `<td class="th-status">${t.status || ""}</td>` +
        `<td class="th-desc">${t.desc || ""}</td>` +
      `</tr>`;
    }).join("");
  }
  const head = `<tr><th>维度</th><th>名称</th><th>当前值</th><th>阈值</th><th>状态</th><th>说明</th></tr>`;
  return `<div class="lab-custom-thresh lab-custom-block-gap">` +
    `<button type="button" class="lab-custom-thresh-toggle">展开数据阈值表 ▾</button>` +
    `<div class="lab-custom-thresh-body" style="display:none">` +
      `<div class="lab-custom-thresh-grid">` +
        `<div class="lab-custom-thresh-col">` +
          `<div class="lab-custom-thresh-col-title danger">高位预警阈值</div>` +
          `<table class="lab-custom-thresh-table"><thead>${head}</thead><tbody>${sideRows("high")}</tbody></table>` +
        `</div>` +
        `<div class="lab-custom-thresh-col">` +
          `<div class="lab-custom-thresh-col-title good">低位机会阈值</div>` +
          `<table class="lab-custom-thresh-table"><thead>${head}</thead><tbody>${sideRows("low")}</tbody></table>` +
        `</div>` +
      `</div>` +
    `</div>` +
  `</div>`;
}

// 合规底栏
function _labCustomFooterHTML(complianceFooter, noDataHint) {
  const foot = complianceFooter || "⚠️ 本分析基于历史数据统计，仅供学习参考，不构成投资建议或交易指令，市场有风险，决策需谨慎。";
  return `<div class="lab-custom-footer lab-custom-block-gap">` +
    `<div class="lab-custom-footer-text">${foot}</div>` +
    (noDataHint ? `<div class="lab-custom-footer-hint">${noDataHint}</div>` : "") +
  `</div>`;
}

// 批次2b:仓位计算依据(6维度综合分 v5 透明化)
// pos = alert.position = {hands, volatility, label, detail}
// detail 含 opp/trend/mom/vol/liq/draw(分值0-100) + score(综合分) + 原始值(ma60_ratio/macd_hist/volatility/amt_pct/drawdown)
function _labCustomPositionDetailHTML(pos) {
  if (!pos || !pos.detail) {
    return `<div class="lab-custom-position">` +
      `<div class="lab-custom-section-title">📐 仓位计算依据</div>` +
      `<div class="lab-custom-position-empty">仓位数据不足(后端 position 未生成)</div>` +
    `</div>`;
  }
  const d = pos.detail;
  const f2 = (v) => (v != null ? Number(v).toFixed(2) : "-");
  // 6维度:[key, 名称, 原始值文案, 权重]
  const dims = [
    ["opp", "机会分", `low_alert = ${f2(d.opp)}`, 0.35],
    ["trend", "趋势分", `MA60比 = ${f2(d.ma60_ratio)}`, 0.20],
    ["mom", "动量分", `MACD hist = ${f2(d.macd_hist)}`, 0.15],
    ["vol", "波动分", `ATR/close = ${f2(d.volatility)}%`, 0.15],
    ["liq", "流动性", `成交额分位 = ${f2(d.amt_pct)}%`, 0.05],
    ["draw", "回撤分", `252日回撤 = ${f2(d.drawdown)}%`, 0.10],
  ];
  const rows = dims.map(([k, name, rawText, w]) => {
    const score = d[k] != null ? Number(d[k]) : null;
    const contrib = score != null ? score * w : null;
    return `<tr class="lab-custom-dim-row">` +
      `<td class="dim-name">${name}</td>` +
      `<td class="dim-raw">${rawText}</td>` +
      `<td class="dim-score">${score != null ? f2(score) : "-"}</td>` +
      `<td class="dim-weight">${(w * 100).toFixed(0)}%</td>` +
      `<td class="dim-contrib">${contrib != null ? contrib.toFixed(2) : "-"}</td>` +
    `</tr>`;
  }).join("");
  const score = d.score != null ? Number(d.score) : null;
  const head = `<tr><th>维度</th><th>原始值</th><th>分值</th><th>权重</th><th>贡献</th></tr>`;
  const totalRow = `<tr class="lab-custom-position-total">` +
    `<td class="dim-name">综合分</td><td class="dim-raw">-</td>` +
    `<td class="dim-score"><b>${score != null ? score.toFixed(2) : "-"}</b></td>` +
    `<td class="dim-weight">100%</td>` +
    `<td class="dim-contrib"><b>${score != null ? score.toFixed(2) : "-"}</b></td>` +
  `</tr>`;
  // 档位映射
  const tier = pos.hands != null ? pos.hands : null;
  const tierText = tier === 3 ? "3手(重仓)" : tier === 2 ? "2手(半仓)" : tier === 1 ? "1手(轻仓)" : "0手(观望)";
  return `<div class="lab-custom-position">` +
    `<div class="lab-custom-section-title">📐 仓位计算依据(6维度综合分 v5)</div>` +
    `<div class="lab-custom-position-score-row">` +
      `<span class="lab-custom-position-score-label">综合分</span>` +
      `<span class="lab-custom-position-score-val">${score != null ? score.toFixed(2) : "-"}</span>` +
      `<span class="lab-custom-position-tier">当前档位:${tierText}</span>` +
    `</div>` +
    `<div class="lab-custom-position-formula">` +
      `公式:0.35×机会 + 0.20×趋势 + 0.15×动量 + 0.15×波动 + 0.05×流动性 + 0.10×回撤 = ` +
      `<b>${score != null ? score.toFixed(2) : "-"}</b>` +
    `</div>` +
    `<table class="lab-custom-dims-table lab-custom-position-table">` +
      `<thead>${head}</thead><tbody>${rows}${totalRow}</tbody>` +
    `</table>` +
    `<div class="lab-custom-position-rules">` +
      `<div class="lab-custom-position-sub-title">档位映射规则</div>` +
      `<ul>` +
        `<li>低机会(<b>low_alert &lt; 35</b>):直接 0手(观望,如国债/海外指数无 A股低位机会)</li>` +
        `<li>综合分 ≥ <b>60</b>:3手(重仓)</li>` +
        `<li>综合分 ≥ <b>50</b>:2手(半仓)</li>` +
        `<li>综合分 ≥ <b>40</b>:1手(轻仓)</li>` +
        `<li>其他:0手(观望)</li>` +
      `</ul>` +
    `</div>` +
    `<div class="lab-custom-position-notes">` +
      `<div class="lab-custom-position-sub-title">各维度算法</div>` +
      `<ul>` +
        `<li><b>机会分</b>(权重35%):low_alert 低位机会,L1-L8 多维加权(0-100),主导仓位</li>` +
        `<li><b>趋势分</b>(20%):close/MA60 偏离度。&gt;1.10→100,&gt;1.05→85,&gt;1.00→70,&gt;0.95→40,&gt;0.90→20,else→0</li>` +
        `<li><b>动量分</b>(15%):MACD hist(DIF-DEA)×2。正且上升→100,正→70,负但上升→40,负→10</li>` +
        `<li><b>波动分</b>(15%):ATR(20)/close×100。≤1.5%→100,≤2.5%→85,≤3.5%→70,≤4.5%→50,≤5.5%→30,&gt;5.5%→10(低波动高分)</li>` +
        `<li><b>流动性</b>(5%):近60日成交额分位。&gt;80%→100,&gt;50%→80,&gt;20%→60,else→40</li>` +
        `<li><b>回撤分</b>(10%):相对252日最高价回撤。&gt;40%→100,&gt;25%→85,&gt;15%→70,&gt;5%→50,else→20(深回撤=低位机会)</li>` +
      `</ul>` +
    `</div>` +
    `<div class="lab-custom-position-backtest">` +
      `<b>回测验证</b>(2026-07-24,v5公式):50 ETF + 120日截尾均值,5/10/20日 hands=3 &gt; hands=1。` +
      `历史回测用 position 分位+RSI 代理 low_alert(真实历史未存),实际效果应优于回测。` +
      `核心价值:区分度(buy_list 3手 80%→15%,有加有砍),非预测未来收益。` +
    `</div>` +
    `<div class="lab-custom-position-disclaimer">` +
      `⚠️ 免责声明:本仓位建议为研究参考,非投资建议。市场有风险,投资需谨慎。` +
    `</div>` +
  `</div>`;
}

// === 场景B重构(B1): purpose-note 通用渲染函数 ===
// 统一 home(app.js 原 insertAdjacentHTML '<div class="home-purpose-note">') + lab(lab.js 原 createElement+className="lab-purpose-note") 两套写法
// variant:
//   "home" / undefined -> 基础类 "purpose-note"(home 尺寸:padding 12px16px/font 13.5px/line-height 1.7,3皮肤用主色变量自动适配)
//   "lab-sm"           -> "purpose-note lab-sm"(lab 小字号修饰:padding 10px14px/font 12.5px/line-height 1.6)
// 文案由 PURPOSE_NOTES(purpose-notes.js)集中配置,调用方传 PURPOSE_NOTES[key]
// 返回创建的元素(桌面/非 lab-sm 为 div; 移动端 lab-sm 为折叠用 details);text 为空/undefined 则不渲染返回 null(防 key 拼错出空框)
function renderPurposeNote(container, text, {variant}={}) {
  if (!text) return null;
  let el;
  // HC22 P1-1: 移动端 lab 子页(variant==="lab-sm")的 purpose 说明折叠成一行 details(点开看全文, -72px);
  //   桌面端(>760px)与 home 等非 lab-sm 调用(variant 为空)继续保持原 <div> 全文展示, 逐字不变。
  const _mobileCollapse = variant === "lab-sm" && window.matchMedia && window.matchMedia("(max-width:760px)").matches;
  if (_mobileCollapse) {
    el = document.createElement("details");
    el.className = "purpose-note purpose-note-collapse lab-sm";
    el.innerHTML = '<summary class="purpose-note-summary">💡 这板块有什么用（点开看）</summary>' +
                   '<div class="purpose-note-body">' + text + '</div>';
  } else {
    el = document.createElement("div");
    el.className = variant === "lab-sm" ? "purpose-note lab-sm" : "purpose-note";
    el.innerHTML = text;
  }
  if (container) container.appendChild(el);
  return el;
}

// === AI仓位建议 K 档评级(2026-08-13 共享单一数据源, §22 一致性: app.js 首页 + lab.js 凯利区两处共用同一份数据/HTML/绑定) ===
// 2026-08-14 #48+#BC: 静态快照由 fixed(每笔1万)/比例法 重算为每日池口径 + 费率重算口径(含最低佣金5元), 与动态重算 _kellyApplyFeeRecompute 数值一致(§22 消除 12.7pt 佣金低估差)
// 2026-09-04 用户拍板方案一(数据驱动): 档位名称不再按 K 序号写死, 改为按峰值资金回撤 dd 从大到小排序分配(dd最大→最激进/次大→次稳健/次小→最稳健/最小→最保守), ★主推=收益率最高档(不写死K1)。本静态快照 name 已按自身 dd 排序派生, 动态由 helper 同规派生(§22 两处一致)
// ⚠ v1.1.4 八键基座历史描述(v1.1.7 起默认=S06 动态, 当前默认以页面实时为准; 此处为静态快照回退兜底): 口径=AI降亏过滤默认=AI宏5+3+1(5=基础5: n2NovSpecialIndustry/excludeSpecialBear四档/janMidRating/janMidSpecial + K2C5 港股追涨剔除; 3=核心3: r7 5月强化+3稳定非5月 / exclAuxCross 辅关注×3/5月交叉 / greedy15; +1=回测剔除波动相关/未入样本信号)+A模式(固定10天)+每日资金池等分+top-K+费率etf_def(含min_commission=5元)+全周期+费率重算
// 数值来源: Node 复算前端 _kellyApplyFeeRecompute 动态链路(lab.js 实际函数, 逐位一致), 数据 generated_at 2026-08-14 02:22; 主推 K1(收益率最高 86.60% 等, 历史 v1.1.4 八键基座口径, 用作动态未就绪时兜底)
var _AI_POSCAP_RATING = {
  1: { name: "最保守", ret: "86.60%", dd: "15.99%", ra: "5.42", n: "1,202", reason: "收益率最高+回撤最小+样本最少,主推★" },
  2: { name: "最激进", ret: "67.61%", dd: "18.64%", ra: "3.63", n: "1,930", reason: "收益率最低+回撤最大" },
  3: { name: "最稳健", ret: "66.24%", dd: "16.19%", ra: "4.09", n: "2,461", reason: "回撤第二大+收益率第三(收益/回撤较优)" },
  4: { name: "次稳健", ret: "63.17%", dd: "17.84%", ra: "3.54", n: "2,870", reason: "收益率第二低+回撤第二大+样本最多" }
};
// #54 2026-08-13 动态化 → 2026-09-04 方案B 拆槽: 两域各自独立动态源(§22 两处一致)
//   凯利区 lab 槽 _AI_POSCAP_RATING_DYNAMIC_LAB: 由 lab.js _kellyApplyFeeRecompute 实时重算写入;
//   首页槽 _AI_POSCAP_RATING_DYNAMIC_HOME: 由 app.js renderOverview 首屏读后端产物 latest_posrating.json 注入
//   (方案B 后端注入, 解决「进/出 lab 首页 K 档值从静态 86.60% 跳变到 lab 动态 163%」——lab 不再写全局槽, 两域源互不串台)。
//   全局槽 _AI_POSCAP_RATING_DYNAMIC 已停用(2026-09-04 起 lab 不再写, 保留定义防旧引用报错)。
// 结构: { computed:bool, date:数据日期, fee:费率档标签, cfg:降亏勾选摘要, values:{1..4:{name,ret,dd,ra,n,reason?,retNum,ddNum,nNum}} }
// 两槽均经 _aiPoscapRatingSrc() 取源(§22 两处一致); 无动态值(未开启 positionCap/未计算/未注入)→回退静态快照 _AI_POSCAP_RATING
var _AI_POSCAP_RATING_DYNAMIC = null;
window._AI_POSCAP_RATING_DYNAMIC = _AI_POSCAP_RATING_DYNAMIC;
var _AI_POSCAP_RATING_DYNAMIC_LAB = null;
window._AI_POSCAP_RATING_DYNAMIC_LAB = _AI_POSCAP_RATING_DYNAMIC_LAB;
var _AI_POSCAP_RATING_DYNAMIC_HOME = null;
window._AI_POSCAP_RATING_DYNAMIC_HOME = _AI_POSCAP_RATING_DYNAMIC_HOME;

// 取当前评级数据源: 动态优先(已计算且 positionCap 当前开启), 否则回退静态快照(标注"快照 08-13")
// poscapKey: 调用方所在域的独立键(凯利区="tds_poscap_lab", 首页="tds_home_poscap"; 2026-08-30 拆键后孤儿键 tds_poscap 已无人写, 不再读)。
// 分流: 首页域读首页槽(后端注入), 凯利域读 lab 槽(lab 实时重算)——两域动态源独立, 互不串台。
// 两域键各自判定 pcOn——首页关 AI 仓位建议(home_poscap.on=false)后本函数正确回退静态快照(标注「快照」而非「实时」)。
function _aiPoscapRatingSrc(poscapKey) {
  var key = poscapKey || "tds_poscap_lab";
  var d = (key === "tds_home_poscap")
    ? window._AI_POSCAP_RATING_DYNAMIC_HOME
    : window._AI_POSCAP_RATING_DYNAMIC_LAB;
  var pcOn = true;
  try {
    var _raw = localStorage.getItem(key);
    if (_raw) { var _p = JSON.parse(_raw); pcOn = !!_p.on; }
  } catch (e) {}
  if (d && d.computed && d.values && pcOn) return { dynamic: true, src: d };
  return { dynamic: false, src: _AI_POSCAP_RATING };
}
// 2026-09-04 用户拍板方案一(数据驱动): 档位名称按峰值资金回撤 ddNum 从大到小排序分配(dd最大→最激进/次大→次稳健/次小→最稳健/最小→最保守),
// ★主推=收益率 retNum 最高档(不写死 K1); 动态/静态快照同走一套派生(§22 两处一致), 数值兼容 retNum/ddNum(动态)与 ret/dd 字符串%(静态快照)
function _aiPoscapRatingRetNumOf(r) {
  if (r && r.retNum != null) return r.retNum;
  if (r && r.ret) return parseFloat(String(r.ret).replace(/%/g, "")) || 0;
  return 0;
}
function _aiPoscapRatingDdNumOf(r) {
  if (r && r.ddNum != null) return r.ddNum;
  if (r && r.dd) return parseFloat(String(r.dd).replace(/%/g, "")) || 0;
  return 0;
}
function _aiPoscapRatingNameByDd(vals, k) {
  var order = [1, 2, 3, 4].filter(function (i) { return vals && vals[i]; });
  order.sort(function (a, b) { return _aiPoscapRatingDdNumOf(vals[b]) - _aiPoscapRatingDdNumOf(vals[a]); });
  var names = ["最激进", "次稳健", "最稳健", "最保守"];
  var idx = order.indexOf(k);
  return idx >= 0 ? names[idx] : (vals && vals[k] ? vals[k].name : "");
}
function _aiPoscapRatingMainPick(vals) {
  var bestK = 1, bestV = -Infinity, i;
  for (i = 1; i <= 4; i++) {
    if (!vals[i]) continue;
    var v = _aiPoscapRatingRetNumOf(vals[i]);
    if (v > bestV) { bestV = v; bestK = i; }
  }
  return bestK;
}
// 动态评级理由派生(收益率最高/回撤最小/样本最少/主推; 静态快照自带 reason 不走此函数); 主推=retMaxK(收益率最高档, 不写死 K1)
function _aiPoscapRatingReasonFor(k, vals) {
  var retMaxK = 1, ddMinK = 1, nMinK = 1, i;
  for (i = 1; i <= 4; i++) {
    if (!vals[i]) continue;
    if (_aiPoscapRatingRetNumOf(vals[i]) > _aiPoscapRatingRetNumOf(vals[retMaxK])) retMaxK = i;
    if (_aiPoscapRatingDdNumOf(vals[i]) < _aiPoscapRatingDdNumOf(vals[ddMinK])) ddMinK = i;
    var nv = vals[i].nNum != null ? vals[i].nNum : 0;
    var n0 = vals[nMinK].nNum != null ? vals[nMinK].nNum : 0;
    if (nv < n0) nMinK = i;
  }
  var parts = [];
  if (k === retMaxK) parts.push("收益率最高");
  if (k === ddMinK) parts.push("回撤最小");
  if (k === nMinK) parts.push("样本最少");
  if (k === retMaxK) parts.push("主推★(收益率最高)");
  if (!parts.length) parts.push("收益回撤居中");
  return parts.join("+");
}
// 生成 K 档评级一行摘要(凯利区 positionCap label data-tip 复用; 与 hoverpop 表同源 §22)
// poscapKey 透传 _aiPoscapRatingSrc(凯利区="tds_poscap_lab" / 首页="tds_home_poscap", 2026-08-30 拆键)
function _aiPoscapRatingSummary(poscapKey) {
  var s = _aiPoscapRatingSrc(poscapKey);
  var isHome = (poscapKey || "tds_poscap_lab") === "tds_home_poscap";
  var vals = s.src.values || _AI_POSCAP_RATING;
  var parts = [1, 2, 3, 4].map(function (k) {
    var r = vals[k];
    if (!r) return "";
    return 'K=' + k + ' ' + _aiPoscapRatingNameByDd(vals, k) + ' 收益率' + r.ret + '/峰值资金回撤' + r.dd + '/样本' + r.n;
  }).filter(Boolean);
  return parts.join('; ') + (s.dynamic
    ? (isHome
      ? ('（每日快照·默认 S06 组合' + (s.src.date ? ' 数据日期 ' + s.src.date : '') + ', 盘后 20:35 自动更新, 不随上方降亏勾选联动）')
      : ('（实时·当前配置/费率/数据' + (s.src.date ? ' ' + s.src.date : '') + '）'))
    : '（快照 08-14·v1.1.4 八键基座历史数字(每日池+费率重算口径, 按当时 etf_def 费率算出; 当前默认费率=etf_main 万0.5/最低0.1元), 当前默认=v1.1.7 S06动态, 以页面实时为准; 当前未开启AI仓位建议或未重算→回退静态历史快照）');
}
// K 档评级 hoverpop 表格 HTML(★主推=收益率最高档 retMaxK 高亮, 不再写死 K=1; app.js/lab.js 两处共用同一份, 数据源=动态优先/静态快照回退, 勿单改数值)
function _aiPoscapRatingPopHtml(poscapKey) {
  var s = _aiPoscapRatingSrc(poscapKey);
  var isHome = (poscapKey || "tds_poscap_lab") === "tds_home_poscap";
  var vals = s.src.values || _AI_POSCAP_RATING;
  var mainK = _aiPoscapRatingMainPick(vals);
  var rows = [1, 3, 4, 2].map(function (k) {
    var r = vals[k];
    if (!r) return "";
    var reason = r.reason || _aiPoscapRatingReasonFor(k, vals);
    return '<tr' + (k === mainK ? ' class="lab-sigkelly-posrate-hl"' : '') + '><td><b>K=' + k + '</b> ' + _aiPoscapRatingNameByDd(vals, k) + (k === mainK ? ' ★主推' : '') + '</td><td>' + r.ret + '</td><td>' + r.dd + '</td><td>' + r.ra + '</td><td>' + r.n + '</td><td>' + reason + '</td></tr>';
  }).join("");
  var srcLabel = s.dynamic
    ? (isHome
      ? '📌 每日快照·默认 S06 组合（' + (s.src.date || '-') + (s.src.fee ? ' · 费率' + s.src.fee : '') + '）：盘后自动生成（latest_posrating.json, 20:35 s06 链）代表默认 S06 全史评级, 不随上方降亏勾选联动重算'
      : '📌 实时·当前配置/费率/数据(' + (s.src.date || '-') + (s.src.fee ? ' · 费率' + s.src.fee : '') + ')：随上方降亏勾选 / 费率档 / 最新数据联动重算(展示层动态化, 未改算法)')
    : '📌 快照 08-14：v1.1.4 八键基座历史数字(每日池+费率重算口径, 按当时 etf_def 费率算出) = AI降亏过滤默认 AI宏5+3+1(基础5+核心3保留入样 + 1回测剔除波动相关/未入样本信号) + A模式(固定10天) + 每日资金池等分+top-K + 费率etf_def(历史快照费率) + 全周期。⚠当前默认=v1.1.7 S06 动态 + 费率etf_main(万0.5,最低0.1元), 以上为动态未就绪时的历史兜底回退, 以页面实时为准。';
  return '<span class="lab-sigkelly-posrate-pop-wrap">' +
    '<div class="lab-sigkelly-posrate-pop">' +
      '<div class="lab-sigkelly-posrate-pop-title">AI仓位建议 · K 档位评级（评级依据=下方回撤矩阵）</div>' +
      '<table class="lab-sigkelly-posrate-table"><thead><tr><th>档位</th><th>收益率</th><th>峰值资金回撤</th><th>风险调整<br>(收益/回撤)</th><th>样本</th><th>评级理由</th></tr></thead><tbody>' + rows + '</tbody></table>' +
      '<div class="lab-sigkelly-posrate-pop-note">⚠ 口径：动态=当前降亏勾选(当前默认=S06 动态, 以页面上方组合为准) + A模式(固定10天) + 每日资金池等分+top-K + 当前费率档(默认etf_main 万0.5,最低0.1元) + 最新数据全周期；静态快照=v1.1.4 八键基座历史数字(2026-08-14 #48+#BC, 按当时 etf_def 费率算出), 仅作动态未就绪时的兜底回退, 当前默认=v1.1.7 S06 动态以页面实时为准。与「历史回测数据」G模式口径不同，勿混用数值。峰值资金回撤=最大回撤金额÷本金(concCap, 峰值同时持仓资金；与回测报告 ddPct=最大回撤÷资金池 口径不同, 数值勿直接对照)</div>' +
      '<div class="lab-sigkelly-posrate-pop-note"><b>K 档到底在选什么（举个 1:1 例子）</b>：每日资金池=每天总共投入 1 万，均分给当日保留的前 K 个信号。选 <b>K1</b>=当天只买最优的那 1 个信号，单笔就是 1 万（全押 1 个，持仓最集中）→ 收益率最高（★主推档=收益率最高档, 实时数字见上方评级表）；选 <b>K3</b>=当天买最优的 3 个信号，每个 10000÷3≈<b>3333 元</b>（鸡蛋分 3 篮子，持仓更分散）→ 收益率更低（实时数字见上方评级表）。价格：K 越大越分散、单日冲高收益越低，但波动和风险也摊薄——想要集中吃大肉就看 ★主推 档（收益率最高, 不固定 K1, 随实时数据变化），想要分散稳健就调大 K。<i>核实源=' + (isHome
        ? '每日快照 latest_posrating.json(S06 默认组合盘后快照, 数据日期见上方标注, 不随勾选联动; 旧 1:1 数字 86.6%/66.2% 为 v1.1.4 八键基座历史快照, 2026-09-04 已清理不写死)'
        : '动态实时重算(随当前配置/费率/数据变化, 以页面 hoverpop 评级表实时数字为准; 旧 1:1 数字 86.6%/66.2% 为 v1.1.4 八键基座历史快照, 2026-09-04 已清理不写死)') + '</i></div>' +
      '<div class="lab-sigkelly-posrate-pop-note">' + srcLabel + '</div>' +
    '</div>' +
  '</span>';
}
// 绑定 AI仓位建议 K 档评级 hoverpop(桌面 hover / 移动端 tap 切换; 自包含定位, 不依赖 lab.js; 与凯利区原 _bindSigKellyPosRatePop 同款逻辑)
// container: 包含 .lab-sigkelly-posrate(trigger) 的容器(首页 sigCard / 凯利区 bar), 全站两处共用
function _bindAiPoscapRatePop(container) {
  if (!container) return;
  var isTouch = window.matchMedia && window.matchMedia("(hover: none)").matches;
  container.querySelectorAll(".lab-sigkelly-posrate").forEach(function (trig) {
    var pop = trig.querySelector(".lab-sigkelly-posrate-pop-wrap");
    if (!pop) return;
    var openByClick = false;
    var show = function () {
      pop.style.display = "block";
      // 定位(同 lab.js _positionSigKellyWmPop): left 相对 trig, 右越界左移但不超左边界
      var pw = pop.offsetWidth;
      var tr = trig.getBoundingClientRect();
      var left = Math.min(0, window.innerWidth - 8 - pw - tr.left);
      left = Math.max(left, 8 - tr.left);
      pop.style.left = left + "px";
    };
    var hide = function () { pop.style.display = "none"; pop.style.left = ""; };
    trig.addEventListener("mouseenter", function () { if (!openByClick) show(); });
    trig.addEventListener("mouseleave", function () { if (!openByClick) hide(); });
    trig.addEventListener("click", function (e) {
      // 2026-08-13 fix(reviewer C1): K/off 按钮点击不再被无条件 stopPropagation 拦截——
      // 首页 .sig-kbtn 是 trigger(.lab-sigkelly-posrate) 的子元素, 事件需冒泡到 sigCard 级委托(_bindSigSwitchRow)才生效;
      // 凯利区 .lab-sigkelly-kbtn 用直接 btn.onclick(target 先执行), 但为一致与稳妥一并放过。
      var t = e.target;
      if (t && t.closest && (t.closest(".sig-kbtn") || t.closest(".lab-sigkelly-kbtn"))) return;
      e.stopPropagation();
      if (isTouch) {
        openByClick = pop.style.display !== "block";
        if (openByClick) show(); else hide();
      }
    });
  });
  // 移动端: 点别处/滚动关闭所有评级 pop(全局绑一次)
  if (isTouch && !document._aiPoscapRateDocBound) {
    document._aiPoscapRateDocBound = true;
    document.addEventListener("click", function (e) {
      if (e.target.closest && e.target.closest(".lab-sigkelly-posrate")) return;
      document.querySelectorAll(".lab-sigkelly-posrate-pop-wrap").forEach(function (p) {
        if (p.style.display === "block") { p.style.display = "none"; p.style.left = ""; }
      });
    }, true);
    window.addEventListener("scroll", function () {
      document.querySelectorAll(".lab-sigkelly-posrate-pop-wrap").forEach(function (p) {
        if (p.style.display === "block") { p.style.display = "none"; p.style.left = ""; }
      });
    }, { passive: true, capture: true });
  }
}

// === 挂到 window,供 lab.js / app.js 跨文件引用 ===
window._AI_POSCAP_RATING = _AI_POSCAP_RATING;
window._AI_POSCAP_RATING_DYNAMIC = _AI_POSCAP_RATING_DYNAMIC;
window._aiPoscapRatingNameByDd = _aiPoscapRatingNameByDd;
window._aiPoscapRatingMainPick = _aiPoscapRatingMainPick;
window._aiPoscapRatingPopHtml = _aiPoscapRatingPopHtml;
window._aiPoscapRatingSummary = _aiPoscapRatingSummary;
window._aiPoscapRatingSrc = _aiPoscapRatingSrc;
window._bindAiPoscapRatePop = _bindAiPoscapRatePop;
window._LAB_CUSTOM_BROAD = _LAB_CUSTOM_BROAD;
window._LAB_CUSTOM_SW = _LAB_CUSTOM_SW;
window._LAB_CUSTOM_DIV = _LAB_CUSTOM_DIV;
window._LAB_CUSTOM_HK = _LAB_CUSTOM_HK;
window._LAB_CUSTOM_GLOBAL = _LAB_CUSTOM_GLOBAL;
window._labCustomCacheBust = _labCustomCacheBust;
window._labCustomLevelClass = _labCustomLevelClass;
window._labCustomLevelText = _labCustomLevelText;
window._labCustomLevelTooltip = _labCustomLevelTooltip;
window._labCustomDefaultHuman = _labCustomDefaultHuman;
window._labCustomScoreSummary = _labCustomScoreSummary;
window._labCustomScoreCardHTML = _labCustomScoreCardHTML;
window._labCustomDimsTableHTML = _labCustomDimsTableHTML;
window._labCustomHistoryHTML = _labCustomHistoryHTML;
window._labCustomThresholdsHTML = _labCustomThresholdsHTML;
window._labCustomFooterHTML = _labCustomFooterHTML;
window._labCustomPositionDetailHTML = _labCustomPositionDetailHTML;
window.renderPurposeNote = renderPurposeNote;

// ===== T3-1(2026-08-23) AI降亏·老37键规格单源 + 7模式预设(common.js 两页常载单源) =====
// 【为什么放 common.js】lab.min.js 由 app 动态注入(lab tab), 首页模拟回测弹窗场景 lab.js 不在场;
//   index.html 常载 common.min.js → 规格层/评估器/模式预设只有这里能让 lab 与弹窗两消费点同源(§22)。
// 【为什么内嵌常量而非走 meta.rules(kelly_loss_features.json)】现状老37键=硬编码谓词零异步依赖;
//   若改读远程 JSON, R2/CF 拉取失败=AI降亏整体失效, 引入新生产故障面违反 §23.7。T1 20新键通道
//   (meta.rules)保持不动; 本表与 meta.rules 同为 spec-driven 风格, 未来后端 per-mode(T3-2)可对齐。
// 【迁移一致性】本表由 lab.js/app.js 旧硬编码谓词逐条转录(scripts/check_fade_predicate_parity.mjs
//   断言迁移前后全量行×57键命中集合逐位一致); 月门 mask 表(_kellyMonthMask/_simMonthMask)保留原值
//   不从规格派生(greedy7 的 q2 组件隐含季度展开成手工 mask, 派生会变宽改变行为)。
// ctx 字段约定: sig/mm/wd/bpb/q/ts/mktD/ratD/etfD = lab _kellyTradeFeatures feats 同名;
//   dd=日; tier/tierAll/tierCyb/rating/mstate = trades 原始字段(market_tier/market_tier_all/
//   market_tier_cyb/rating/market_state)。组件内各条件 AND, any 数组内组件 OR。
var _KELLY_FADE_LEGACY_SPECS = {
  // ---- 前置简单键(gate=0, 判定不进月门块, 输入=trades 原始字段组装的 ctx) ----
  excludeAux:            { gate: 0, any: [{ sig: "buy_aux" }] },
  marketTiming:          { gate: 0, any: [{ mstateNotTrue: 1 }] },
  excludeMonth:          { gate: 0, any: [{ mmIn: ["03", "05"] }] },
  excludeRatingLow:      { gate: 0, any: [{ ratingIsLow: 1 }] },
  excludeAuxCross:       { gate: 0, any: [{ sig: "buy_aux", mmIn: ["03", "05"] }] },
  excludeSpecialBear:    { gate: 0, any: [{ sig: "buy_special", tierIn: ["熊市·主跌", "下降期"] }] },
  legacyMa60Special:     { gate: 0, any: [{ sig: "buy_special", mstateFalse: 1 }] },
  declinePhaseSpecial:   { gate: 0, any: [{ sig: "buy_special", tierAll: "下降期" }] },
  excludeSpecialBearCyb: { gate: 0, any: [{ sig: "buy_special", tierCybIn: ["熊市·主跌", "下降期"] }] },
  bullAuxBackupStop:     { gate: 0, any: [{ sigIn: ["buy_aux", "buy_backup"], tier: "牛市·主升" }] },
  // ---- 门控块键(gate=1, v3/v4/r3/jan/k2 五组共享月门短路, 输入=feats 缓存对象) ----
  n1MarTueHigh:          { gate: 1, any: [{ mm: "03", wd: 2, bpb: "high" }] },
  n2NovSpecialIndustry:  { gate: 1, any: [{ sig: "buy_special", mm: "11", mkt: "industry" }] },
  r8PureNonMay:          { gate: 1, any: [{ mm: "03", wd: 2, bpb: "high" }, { sig: "buy_special", mm: "11", mkt: "industry" }, { sig: "buy_special", mm: "11", wd: 0 }] },
  n3NovSpecialMon:       { gate: 1, any: [{ sig: "buy_special", mm: "11", wd: 0 }] },
  n4AMay:                { gate: 1, any: [{ mkt: "a", mm: "05" }] },
  r7MayReinforced:       { gate: 1, any: [{ mkt: "a", mm: "05" }, { rat: "mid", mm: "05" }, { mm: "05", bpb: "vlow" }, { mm: "03", wd: 2, bpb: "high" }, { sig: "buy_special", mm: "11", mkt: "industry" }, { sig: "buy_special", mm: "11", wd: 0 }] },
  n5MayVlow:             { gate: 1, any: [{ mm: "05", bpb: "vlow" }] },
  n6MidMay:              { gate: 1, any: [{ rat: "mid", mm: "05" }] },
  r10May6NonMay:         { gate: 1, any: [{ mm: "05" }, { mm: "03", wd: 2, bpb: "high" }, { sig: "buy_special", mm: "11", mkt: "industry" }, { sig: "buy_special", mm: "11", wd: 0 }, { sig: "buy_special", mm: "11", bpb: "low" }, { sig: "buy_special", mm: "03", mkt: "industry" }, { mm: "03", wd: 2, sig: "buy_aux" }] },
  v4cSimple:             { gate: 1, any: [{ mm: "03", wd: 2, sig: "buy_aux" }] },
  v4b:                   { gate: 1, any: [{ mkt: "a", mm: "05", sig: "buy_special", etf: "related" }] },
  greedy7:               { gate: 1, any: [{ sig: "buy_special", mm: "05" }, { sig: "buy_special", mm: "11", mkt: "concept" }, { sig: "buy_special", mm: "03" }, { sig: "buy_aux", mm: "01" }, { q: 2, bpb: "vlow", sig: "buy_aux", mkt: "concept" }, { sig: "buy", mm: "01" }, { mm: "03", wd: 2, mkt: "concept", rat: "low" }] },
  v4d:                   { gate: 1, any: [{ mm: "12", wd: 1, sig: "buy_aux", tsMax: 50 }] },
  v4j:                   { gate: 1, any: [{ mm: "05", bpb: "vlow", sig: "buy_special" }] },
  v4i:                   { gate: 1, any: [{ sig: "buy_special", mm: "05", mkt: "concept", wd: 0 }] },
  greedy10:              { gate: 1, any: [{ sig: "buy_special", mm: "05" }, { sig: "buy_special", mm: "11", mkt: "concept" }, { sig: "buy_special", mm: "03" }, { sig: "buy_aux", mm: "01" }, { q: 2, bpb: "vlow", sig: "buy_aux", mkt: "concept" }, { sig: "buy", mm: "01" }, { mm: "03", wd: 2, mkt: "concept", rat: "low" }, { sig: "buy_aux", mm: "12", tsMax: 50 }, { mm: "06", bpb: "vlow", rat: "low" }, { sig: "buy_aux", mm: "05" }] },
  v4f:                   { gate: 1, any: [{ sig: "buy", mm: "06", wd: 2, etf: "related" }] },
  v4g:                   { gate: 1, any: [{ mkt: "global", q: 1, sig: "buy_aux", rat: "low" }] },
  v4m:                   { gate: 1, any: [{ sig: "buy_special", mm: "09", wd: 2 }] },
  v4k:                   { gate: 1, any: [{ sig: "buy", mm: "01", bpb: "high" }] },
  greedy15:              { gate: 1, any: [{ sig: "buy_special", mm: "05" }, { sig: "buy_special", mm: "11", mkt: "concept" }, { sig: "buy_special", mm: "03" }, { sig: "buy_aux", mm: "01" }, { q: 2, bpb: "vlow", sig: "buy_aux", mkt: "concept" }, { sig: "buy", mm: "01" }, { mm: "03", wd: 2, mkt: "concept", rat: "low" }, { sig: "buy_aux", mm: "12", tsMax: 50 }, { mm: "06", bpb: "vlow", rat: "low" }, { sig: "buy_aux", mm: "05" }, { sig: "buy_special", mm: "11", mkt: "industry" }, { mm: "04", wd: 1, mkt: "concept", tsMax: 50 }, { mkt: "global", q: 1, sig: "buy_aux", rat: "low" }, { mm: "01", bpb: "low", sig: "buy_special", mkt: "concept" }, { sig: "buy_special", mm: "09", wd: 2 }] },
  a5NovMidSpecial:       { gate: 1, any: [{ sig: "buy_special", mm: "11", ddMin: 11, ddMax: 20 }] },
  a45NovMidLateSpecial:  { gate: 1, any: [{ sig: "buy_special", mm: "11", ddMin: 11 }] },
  janMidRating:          { gate: 1, any: [{ mm: "01", ddMin: 11, ddMax: 20, rat: "mid" }] },
  janMidSpecial:         { gate: 1, any: [{ sig: "buy_special", mm: "01", ddMin: 11, ddMax: 20 }] },
  k2c5HkChase:           { gate: 1, any: [{ sigIn: ["buy_special", "buy_backup"], mkt: "hk" }] },
  k3ConceptBuy:          { gate: 1, any: [{ sig: "buy", mkt: "concept" }] }
};
var _KELLY_FADE_FRONT_KEY_ORDER = [
  "excludeAux", "marketTiming", "excludeMonth", "excludeRatingLow", "excludeAuxCross",
  "excludeSpecialBear", "legacyMa60Special", "declinePhaseSpecial", "excludeSpecialBearCyb",
  "bullAuxBackupStop"
];
var _KELLY_FADE_GATE_KEY_ORDER = [
  "n1MarTueHigh", "n2NovSpecialIndustry", "r8PureNonMay", "n3NovSpecialMon", "n4AMay",
  "r7MayReinforced", "n5MayVlow", "n6MidMay", "r10May6NonMay",
  "v4cSimple", "v4b", "greedy7", "v4d", "v4j", "v4i", "greedy10", "v4f", "v4g", "v4m", "v4k", "greedy15",
  "a5NovMidSpecial", "a45NovMidLateSpecial", "janMidRating", "janMidSpecial",
  "k2c5HkChase", "k3ConceptBuy"
];
function _tdsFadeSpecHit(key, c) {
  var sp = _KELLY_FADE_LEGACY_SPECS[key];
  if (!sp) return false;
  var arr = sp.any;
  for (var i = 0; i < arr.length; i++) {
    var p = arr[i];
    if (p.sig != null && c.sig !== p.sig) continue;
    if (p.sigIn != null && p.sigIn.indexOf(c.sig) < 0) continue;
    if (p.mm != null && c.mm !== p.mm) continue;
    if (p.mmIn != null && p.mmIn.indexOf(c.mm) < 0) continue;
    if (p.ddMin != null && !(c.dd >= p.ddMin)) continue;
    if (p.ddMax != null && !(c.dd <= p.ddMax)) continue;
    if (p.wd != null && c.wd !== p.wd) continue;
    if (p.bpb != null && c.bpb !== p.bpb) continue;
    if (p.q != null && c.q !== p.q) continue;
    if (p.tsMax != null && !(Number(c.ts) < p.tsMax)) continue;
    if (p.mkt != null && c.mktD !== p.mkt) continue;
    if (p.etf != null && c.etfD !== p.etf) continue;
    if (p.rat != null && c.ratD !== p.rat) continue;
    if (p.tier != null && c.tier !== p.tier) continue;
    if (p.tierIn != null && p.tierIn.indexOf(c.tier) < 0) continue;
    if (p.tierAll != null && c.tierAll !== p.tierAll) continue;
    if (p.tierCybIn != null && p.tierCybIn.indexOf(c.tierCyb) < 0) continue;
    if (p.ratingIsLow != null && c.rating !== "low") continue;
    if (p.mstateNotTrue != null && c.mstate === true) continue;
    if (p.mstateFalse != null && c.mstate !== false) continue;
    return true;
  }
  return false;
}

// ---- AI降亏 8 模式预设(权威=T2 卡 _KELLY_MODE_COMPARE_CARDS+mine24_compare.json; 文案从卡转录) ----
// keys 全部 ⊆ 58 键(FRONT 10 + GATE 27 + T1 20 + X1); caliber 口径标注随选项展示(A/B/C=叠9键 / NEW 族=换基座)。
// ⭐ v20260826(用户拍板, §23.7 已确认可改历史功能): ①预设新增 stars 字段(纯展示层=S06 3星/a9·new14·new15 2星/
//   p9·b9 1星/p8·c9 无星), 仅用于下拉「星多靠前、无星殿后(保持原相对序)」排序与前缀展示, 键集/判定/默认值零变化;
//   ②NEW2 18键(new18) 对照档从下拉移除(用户:"不用对照啦 14+1 对照够啦"): 仅删本表条目, 后端 RECENT_KEYS 打标集不动(自定义手勾键仍需打标);
//   【更新 2026-08-26】「🧩 AI 降亏组成对比」区 18键方案卡亦已移除(用户:"18和14键差异太小了...18不要了"), lab.js _KELLY_MODE_COMPARE_CARDS 同步删条目;
//   已存 new18 模式记忆的浏览器在四个消费点读取处经 _tdsFadeModeById 校验失败自动回默认(_KELLY_FADE_DEFAULT_MODE),
//   不空白不报错。下拉渲染顺序由 _tdsFadeModeDisplayList 统一给出(stars 稳定降序+原相对序兜底), 其余按 id 消费方不受影响。
// ⚠ v1.1.5(2026-08-24 用户拍板): 默认基座从 p8(8键, v1.1.2) 切换为 new14(NEW 14键)——依据 mine28(AUTO 轮动
//   样本外全 FAIL+天花板作弊仍输单持)+mine30 记分板(NEW14 全史第一 +122,648/mdd -4,178 vs 八键 +66,530/-18,190,
//   费后 K1 V2 回补 cap13 口径)。p8 保留为可手动选的对照档位不删(§23.7 只增不改精神: 老口径可回选)。
//   所有「null/缺失回退默认」消费点统一引用 _KELLY_FADE_DEFAULT_MODE 单源, 禁止各自硬编码 "p8"/"new14" 字面量。
var _KELLY_FADE_T1_KEYS = [
  "r2gLowRatingQ3", "n1NorthOutflow", "t1LowTurnSpecial", "d1LowDivYield", "q1QvixLowPct",
  "h1VolChgHighA", "m1MarginDownBull", "d2LowDivBull", "p1LowDivBackup", "v1HighVol20",
  "s1SentALow", "r1VolRatioLow", "r2bSpecialGlobal", "n2NorthOutConcept", "v2Vol20Gt25",
  "s2SentHs300Low", "w1BackupDecline", "a1BullAllStop", "v3Vol20LowPct", "ad1AdlineHot",
  // X1(mine29c 2026-08-24, NEW14+1·15键可选档成员; 非挖掘产出故排末位; 与 loss_rules.NEW_KEYS_PROD 同步)
  "excludeTierNone"
];
var _KELLY_FADE_ALL_KEYS = _KELLY_FADE_FRONT_KEY_ORDER.concat(_KELLY_FADE_GATE_KEY_ORDER, _KELLY_FADE_T1_KEYS);
var _KELLY_FADE_MODE_PRESETS = [
  { id: "p8", name: "8键(旧默认·对照)", tagline: "v1.1.2 基座·稳定参照", caliber: "✓ v1.1.4 及以前默认(现对照档)", calWarn: false,
    keys: ["excludeSpecialBear", "n2NovSpecialIndustry", "janMidRating", "janMidSpecial", "k2c5HkChase", "r7MayReinforced", "excludeAuxCross", "greedy15"] },
  { id: "p9", name: "⭐ 9键", tagline: "8键+候选1·牛市辅备买拦截", caliber: "✓ 叠 8 键(+候选1)", calWarn: false, stars: 1,
    keys: ["excludeSpecialBear", "n2NovSpecialIndustry", "janMidRating", "janMidSpecial", "k2c5HkChase", "r7MayReinforced", "excludeAuxCross", "greedy15", "bullAuxBackupStop"] },
  // HOT(2026-11-22 用户拍板, 2026-11-30 拍板统一 v1.1.7 现网基准口径): 老档双第一, 仅展示层角标, 键集/判定/默认零变化
  // 数字单一数据源=./hot-tier-metrics.json(禁在本文件硬编码, 机检 test_hot_tier_metrics_20261130.py)
  { id: "a9", name: "⭐⭐ A 进攻王", tagline: "近端牛市吃满·回撤恢复快", caliber: "⚠ 叠 9 键口径(叠加规则非独立组合)", calWarn: true, stars: 2, hot: true,
    keys: ["excludeSpecialBear", "n2NovSpecialIndustry", "janMidRating", "janMidSpecial", "k2c5HkChase", "r7MayReinforced", "excludeAuxCross", "greedy15", "bullAuxBackupStop", "t1LowTurnSpecial", "q1QvixLowPct", "m1MarginDownBull", "v1HighVol20", "r1VolRatioLow", "k3ConceptBuy", "r2bSpecialGlobal", "r2gLowRatingQ3"] },
  // HOT(2026-11-22 用户拍板, 2026-11-30 统一 v1.1.7 现网基准口径): 最大回撤见 hot-tier-metrics.json(数据验证); 文案不用「最」字绝对词, 避免与 NEW14 冻结公示「回撤最浅」同屏互斥
  { id: "b9", name: "⭐ B 均衡卡", tagline: "每项不差无短板·K档最钝感", caliber: "⚠ 叠 9 键口径(叠加规则非独立组合)", calWarn: true, stars: 1, hot: true,
    keys: ["excludeSpecialBear", "n2NovSpecialIndustry", "janMidRating", "janMidSpecial", "k2c5HkChase", "r7MayReinforced", "excludeAuxCross", "greedy15", "bullAuxBackupStop", "t1LowTurnSpecial", "q1QvixLowPct", "m1MarginDownBull", "r1VolRatioLow", "r2bSpecialGlobal", "r2gLowRatingQ3"] },
  { id: "c9", name: "C 防守", tagline: "笔数最少·熊市少亏", caliber: "⚠ 叠 9 键口径(速查卡注: 真选 C 应叠 8 键下线候选1)", calWarn: true,
    keys: ["excludeSpecialBear", "n2NovSpecialIndustry", "janMidRating", "janMidSpecial", "k2c5HkChase", "r7MayReinforced", "excludeAuxCross", "greedy15", "bullAuxBackupStop", "n1NorthOutflow", "t1LowTurnSpecial", "d1LowDivYield", "h1VolChgHighA", "m1MarginDownBull", "p1LowDivBackup", "r2bSpecialGlobal"] },
  { id: "new14", name: "⭐⭐ NEW 14键", tagline: "新防守王·全史第一+回撤最浅", caliber: "✓ v1.1.5~v1.1.6 默认·现对照档", calWarn: false, stars: 2,
    keys: ["r10May6NonMay", "greedy15", "janMidSpecial", "k2c5HkChase", "k3ConceptBuy", "declinePhaseSpecial", "n1NorthOutflow", "t1LowTurnSpecial", "d1LowDivYield", "q1QvixLowPct", "h1VolChgHighA", "m1MarginDownBull", "p1LowDivBackup", "r2bSpecialGlobal"] },
  // new18(NEW2 18键) 已从下拉移除(v20260826 用户拍板"不用对照啦 14+1 对照够啦"): 条目删除,
  // 后端 RECENT_KEYS 打标集保留; 老记忆经消费点校验自动回默认。
  // 【更新 2026-08-26】组成对比区方案卡(lab.js _KELLY_MODE_COMPARE_CARDS)亦已移除(同日用户拍板"18和14键差异太小了")。
  { id: "new15", name: "⭐⭐ NEW14+1 · 15键", tagline: "NEW14+整剔有跟踪ETF象限(none/null)·回撤改善档", caliber: "⚠ 重构换基座(NEW 族扩展·可选档非默认)", calWarn: true, stars: 2,
    // X1=整剔 track_tier=none/null 象限(mine29c 2026-08-24 用户拍板保留为可选档; 同日用户拍板 X1 扩围
    // 「一起扩」剔 null, 与回测 etf_has_track 卡/首页筛选档4口径完全统一)。⚠诚实标注: 下述数字均为扩围前
    // 仅剔 none 口径(mine29c), 扩围后作废待正式穷举回测重算: 全史仅剔 17 笔毛 +584.62(费 359.07 净 +225.56),
    // 近 5 年 12 笔净 -1,450.66 但补位回收 +1,253.96(页面口径); mdd -4,178→-3,550。默认仍=new14(§23.7)。
    keys: ["r10May6NonMay", "greedy15", "janMidSpecial", "k2c5HkChase", "k3ConceptBuy", "declinePhaseSpecial", "n1NorthOutflow", "t1LowTurnSpecial", "d1LowDivYield", "q1QvixLowPct", "h1VolChgHighA", "m1MarginDownBull", "p1LowDivBackup", "r2bSpecialGlobal", "excludeTierNone"] },
  // S06(codex-task-20260825-001, B级用户拍板): 大盘领先动态切换·v1.1.7 起为默认档(综合auto王者, 用户拍板观察期)。
  // ⚠dynamic:true = 非静态键组合, 本条目禁止携带 keys; 四消费点遇 s06 必须按「信号日期」读快照
  //   effective_mode(a9/new14)再套对应基座键集, 禁止展开成静态 keys(handoff §四)。
  // 阈值/状态机唯一事实源 = scripts/gen_kelly_mode_s06_state.py → static-site/data/kelly_mode_s06_state.json,
  //   本文件零硬编码阈值(§22 登记点纪律); 下方 tooltip 文案数值仅为 §21 公示, 与生成器逐位一致由
  //   scripts/check_s06_state.py 机检把关。回测对照锚点(codex008 F2 held 新语义引擎重跑 2026-08-26):
  //   验段净利 +100,572.43 / mdd -3,811.27 / 强平 +82,761.50 vs 静态 NEW14+1 +83,718.16。
  { id: "s06", name: "⭐️⭐️⭐️ S06 · 大盘领先切换(默认)", tagline: "小盘弱→A进攻王·否则NEW14(动态)", caliber: "✓ v1.1.7 起默认·动态切换", calWarn: false, dynamic: true, stars: 3 },
  // S06+1(2026-08-29 用户拍板形态乙观察档): S06 动态基座 + 「仅 K=1 从候选池剔除 rating_high」附加规则,
  //   K=2/3/4 完全保留(=S06 基线 Δ=0)。⚠dynamic:true=与 s06 同走 per-date 快照链(_tdsS06FiltersForDate),
  //   禁止展开静态 keys; 附加规则=消费点在候选池收集/每日 top-K 前经 _tdsS06P1Active(modeId,K) 判定,
  //   K===1 时跳过 rating_high 区(让 mid/low 递补), K!=1 不剔(与 S06 逐位一致)。纯新增档, 默认仍 s06 不受影响。
  //   回测对照锚点(基准 v1.1.8 S06动态 a9/new14 按日切, 每日池等分, 费率 etf_main, /tmp/s06p1_report.txt 形态乙节):
  //   K=1 全史 S06 +1,950,519 → S06+1 +1,958,983(剔20笔 Δ+8,464/+0.4pp); 近1年 +292,928 → +301,306(Δ+8,378/+0.8pp);
  //   K=2/3/4 Δ=0(数字逐位等于 S06 基线); 回撤无变化。诚实标注: 样本量小(剔20笔)、让位依赖每日排序非独立同分布=观察档非结论。
  { id: "s06p1", name: "⭐ S06+1 · 仅K1剔高评级(观察)", tagline: "S06基座·K=1剔高评级(观察)", caliber: "⚠ 仅K=1剔高评级·观察档非默认(K2/3/4=S06基线)", calWarn: true, dynamic: true, stars: 1 }
];
var _KELLY_FADE_DEFAULT_MODE = "s06"; // v1.1.7(2026-08-26) 默认切 S06·大盘领先动态切换(综合auto王者, 用户拍板观察期); v1.1.5~v1.1.6=new14
// 下拉展示顺序(v20260826 用户拍板): 有星在前星多靠前, 无星跟在 1 星组后沿用原相对序——稳定排序(同星数不改变
// 原相对顺序), 默认选中值(p8/new14)与键集判定不受影响; 仅 _tdsFadeModeSelectHTML 渲染消费。
function _tdsFadeModeDisplayList() {
  return _KELLY_FADE_MODE_PRESETS
    .map(function (p, i) { return { p: p, i: i }; })
    .sort(function (a, b) {
      var sa = a.p.stars || 0, sb = b.p.stars || 0;
      if (sa !== sb) return sb - sa;   // 星多靠前(降序); 无星=0 殿后
      return a.i - b.i;                // 同星级沿用原相对序(Array.prototype.sort 现代引擎为稳定排序, 双保险仍显式比原索引)
    })
    .map(function (x) { return x.p; });
}
function _tdsFadeModeById(id) {
  for (var i = 0; i < _KELLY_FADE_MODE_PRESETS.length; i++) {
    if (_KELLY_FADE_MODE_PRESETS[i].id === id) return _KELLY_FADE_MODE_PRESETS[i];
  }
  return null;
}
// 把模式键组合写进 filters 对象: 58 个 fade 键先全部置 false 再按预设点亮(non-fade 键如 positionCap/K 不动)
// s06(dynamic)无静态 keys → 返回 false(调用方须改走 _tdsS06FiltersForDate 按日期取基座 filters)
function _tdsFadeModeApply(modeId, filters) {
  var p = _tdsFadeModeById(modeId);
  if (!p || !filters) return false;
  if (p.dynamic || !Array.isArray(p.keys)) return false;
  for (var i = 0; i < _KELLY_FADE_ALL_KEYS.length; i++) filters[_KELLY_FADE_ALL_KEYS[i]] = false;
  for (var j = 0; j < p.keys.length; j++) filters[p.keys[j]] = true;
  return true;
}
// 由 filters 反查当前匹配的模式 id(全等匹配; 不匹配任何预设=null=自定义态; dynamic 预设无静态形态必跳过)
function _tdsFadeModeMatch(filters) {
  if (!filters) return null;
  for (var i = 0; i < _KELLY_FADE_MODE_PRESETS.length; i++) {
    var p = _KELLY_FADE_MODE_PRESETS[i];
    if (p.dynamic || !Array.isArray(p.keys)) continue;
    var ok = true;
    for (var j = 0; j < _KELLY_FADE_ALL_KEYS.length; j++) {
      var k = _KELLY_FADE_ALL_KEYS[j];
      if (!!filters[k] !== (p.keys.indexOf(k) >= 0)) { ok = false; break; }
    }
    if (ok) return p.id;
  }
  return null;
}
// 模式下拉 HTML(withCustom=true 时附加「自定义」占位项, lab 标签区用; 弹窗无标签区不需要)
// ── 四消费点统一下拉组件(T3-1修复批 2026-08-23, §23.3 举一反三)──
//   HTML 层=_tdsFadeModeSelectHTML(id, 当前值, 是否含自定义项, 类名, tooltip);
//   挂载层=_tdsFadeModeSelectMount(挂载点, {id/value/withCustom/cls/title/onchange});
//   样式=.tds-fade-mode-wrap/.tds-fade-mode-sel(style.css 公共段单份, 各页不留私有副本)。
//   已接入: lab 凯利区(lab.js _renderSigKellyBar)、模拟回测弹窗(app.js _openSimBacktestModal);
//   待接(T3-2): 首页 AI 建议卡、AI 监控卡——直接复用本组件, 不再各写一份 select。
// ── 可见层压缩折叠(2026-11-22 用户拍板): 主列表保留 4 档 + 其余 5 档收「更多模式」折叠区(默认收起·档位不删) ──
// 实现要点(§23.7 冻结: 默认行为零变化):
//   ① 原生 <select id=...> 仍是唯一值源/记忆载体(4 消费点按 el.value + change 读写, 10+ 验收脚本零改),
//      但视觉上退为覆盖在触发按钮上的隐藏层(opacity:0/pointer-events:none, 外框尺寸与外层一致, 同行断言/宽度断言不受影响);
//   ② 可见层=触发按钮 + 面板(主 4 档 + <details>「更多模式(5 档·已收纳)」), 点击委托单份实现(本文件 _tdsFadeModeDdInit);
//   ③ 选档写回 select 后派发冒泡 change → 既有 4 消费点绑定路径原样生效; 折叠区已选档在触发按钮显示当前选中名,
//      重开面板时折叠区自动展开并高亮(折叠≠失效)。
var _TDS_FADE_DD_MAIN_IDS = ["s06", "a9", "new14", "b9"];
var _TDS_FADE_DD_MORE_LABEL = "更多模式(5 档·已收纳)";
function _tdsFadeModeEscHTML(s) {
  return String(s == null ? "" : s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}
// ===== HOT 档指标单一数据源(2026-11-30 用户拍板: 统一 v1.1.7 现网基准口径) =====
// 真源=./hot-tier-metrics.json。本文件下拉 hotTip 与 lab.js 组成对比卡都经这里取数/格式化,
// JS 里禁止硬编码这些数字(机检 scripts/tests/test_hot_tier_metrics_20261130.py)。
// 取数失败(网络/文件缺)只降级成「无数字版」文案, 不白屏、不编数字。
window._HOT_TIER_METRICS = null;        // 原始 JSON(单一数据源)
window._HOT_TIER_METRICS_ERROR = null;  // 加载失败原因(诊断用)
window._HOT_TIER_METRICS_READY = null;  // Promise<void>, lab.js 需要时 await
window._hotTierRaw = function (tier, key) {
  var m = window._HOT_TIER_METRICS;
  var t = m && m.tiers ? m.tiers[tier] : null;
  if (!t) return null;
  var v = t[key];
  return (typeof v === "number" && isFinite(v)) ? v : null;
};
// 普通千分位(正数不带 +);取不到返回 ""
window._hotTierNum = function (tier, key) {
  var v = window._hotTierRaw(tier, key);
  return v == null ? "" : v.toLocaleString("en-US");
};
// 带正号千分位(涨跌/盈亏口径, 正数补 + 号)
window._hotTierSigned = function (tier, key) {
  var v = window._hotTierRaw(tier, key);
  if (v == null) return "";
  return (v > 0 ? "+" : "") + v.toLocaleString("en-US");
};
// 口径元信息(基线版本/数据截止日), 供公示文案拼接
window._hotTierMeta = function (tier, key) {
  var m = window._HOT_TIER_METRICS;
  var t = m && m.tiers ? m.tiers[tier] : null;
  if (t && t[key]) return t[key];
  return m ? m[key] : null;
};
// 口径标注(基线版本 + 数据截止日, 全部取自 JSON, 不在这里写死日期)
function _hotTierCaliberSuffix(tier) {
  var ver = window._hotTierMeta(tier, "baseline_version");
  var s = String(window._hotTierMeta(tier, "data_as_of") || "");
  if (!ver || s.length !== 8) return "";
  return "（" + ver + " 现网基准口径，数据到 " + s.slice(0, 4) + "-" + s.slice(4, 6) + "-" + s.slice(6, 8) + "）";
}
// 各档 hotTip 文案构造器: 数字全部来自上面的取数函数(改措辞只改这里)
var _HOT_TIER_TIP_BUILDERS = {
  a9: function () {
    var net = window._hotTierNum("a9", "net_profit");
    var y1 = window._hotTierSigned("a9", "y1");
    if (!net || !y1) return "";
    return "历史效果最好的档: 净利 " + net + "、近1年 " + y1 + " 老档双第一(数据验证)" + _hotTierCaliberSuffix("a9");
  },
  b9: function () {
    var mdd = window._hotTierNum("b9", "max_dd");
    if (!mdd) return "";
    return "最大回撤 " + mdd + ",持仓更稳(数据验证)" + _hotTierCaliberSuffix("b9");
  }
};
var _HOT_TIER_TIP_FALLBACK = { a9: "历史效果最好的档(数据验证)", b9: "持仓更稳(数据验证)" };
function _tdsHotTierTip(p) {
  if (!p || !p.hot) return "";
  var build = _HOT_TIER_TIP_BUILDERS[p.id];
  var txt = build ? build() : "";
  return txt || _HOT_TIER_TIP_FALLBACK[p.id] || "历史效果最好的档(数据验证)";
}
// HOT 角标: 样式类独立(.hot-tier-badge 与已上线 NEW 角标同款药丸风), 仅展示层; title=hover 一句白话数据依据
function _tdsFadeModeHotBadgeHTML(p) {
  if (!p || !p.hot) return "";
  return '<span class="hot-tier-badge" data-hot="1" title="' + _tdsFadeModeEscHTML(_tdsHotTierTip(p)) + '">HOT</span>';
}
// 指标 JSON 晚于下拉渲染到达时, 回填已渲染的角标 title(触发按钮 cur-hot + 面板各档 HOT 角标)
function _tdsHotTierRefreshBadges() {
  try {
    var ws = document.querySelectorAll(".tds-fade-mode-dd");
    for (var i = 0; i < ws.length; i++) {
      var w = ws[i];
      if (typeof _tdsFadeModeDdSync === "function") _tdsFadeModeDdSync(w);
      var opts = w.querySelectorAll("[data-fade-mode-opt]");
      for (var j = 0; j < opts.length; j++) {
        var p = (typeof _tdsFadeModeById === "function") ? _tdsFadeModeById(opts[j].getAttribute("data-fade-mode-opt")) : null;
        var badge = opts[j].querySelector(".hot-tier-badge");
        if (badge && p && p.hot) badge.setAttribute("title", _tdsHotTierTip(p));
      }
    }
  } catch (e) { /* 回填失败不影响页面, 只是文案停在无数字版 */ }
  // lab.js 组成对比卡若已渲染, 同步回填(该函数由 lab.js 注册)
  if (typeof window._hotTierRefreshLab === "function") {
    try { window._hotTierRefreshLab(); } catch (e2) {}
  }
}
// 加载单一数据源(fetchJSON=app.js 统一加载器, 自带备站/ssd 兜底); 失败只降级不白屏
function _hotTierMetricsLoad() {
  if (window._HOT_TIER_METRICS_READY) return;
  if (typeof fetchJSON !== "function") {
    window._HOT_TIER_METRICS_ERROR = "fetchJSON unavailable";
    window._HOT_TIER_METRICS_READY = Promise.resolve();
    return;
  }
  window._HOT_TIER_METRICS_READY = fetchJSON("./hot-tier-metrics.json", 15000).then(function (d) {
    if (d && d.tiers) {
      window._HOT_TIER_METRICS = d;
      _tdsHotTierRefreshBadges();
    } else {
      window._HOT_TIER_METRICS_ERROR = "empty payload";
      console.warn("[hot-tier-metrics] 返回空内容, HOT 文案降级为无数字版本");
    }
  }).catch(function (e) {
    window._HOT_TIER_METRICS_ERROR = (e && e.message) || String(e);
    console.warn("[hot-tier-metrics] 加载失败, HOT 文案降级为无数字版本:", window._HOT_TIER_METRICS_ERROR);
  });
}
// ⚠ 必须等 DOMContentLoaded: common.min.js 先于 app.min.js 执行, 此刻 fetchJSON 尚未定义;
//   DOMContentLoaded 在所有 defer 脚本执行完之后才触发(兼容脚本被动态后加载的 complete 分支)。
if (document.readyState === "complete") {
  _hotTierMetricsLoad();
} else {
  document.addEventListener("DOMContentLoaded", _hotTierMetricsLoad);
}
function _tdsFadeModeOptHTML(p, selectedId) {
  var on = p.id === selectedId;
  return '<button type="button" class="tds-fade-mode-opt' + (on ? " is-active" : "") + '" data-fade-mode-opt="' + _tdsFadeModeEscHTML(p.id) + '" role="option" aria-selected="' + (on ? "true" : "false") + '">' +
    '<span class="tds-fade-mode-opt-name">' + _tdsFadeModeEscHTML(p.name) + "</span>" +
    _tdsFadeModeHotBadgeHTML(p) +
    '<span class="tds-fade-mode-opt-tag">' + _tdsFadeModeEscHTML(p.tagline) + (p.calWarn ? " ⚠" : "") + "</span>" +
  "</button>";
}
function _tdsFadeModeDdSync(w) {
  if (!w) return;
  var sel = w.querySelector("select");
  if (!sel) return;
  var curName = null;
  var p = (typeof _tdsFadeModeById === "function") ? _tdsFadeModeById(sel.value) : null;
  if (p) curName = p.name;
  else if (sel.value === "custom") curName = "⚙️ 自定义(手动勾选生成)";
  else curName = sel.value || "";
  var cur = w.querySelector(".tds-fade-mode-cur");
  if (cur) cur.textContent = curName;
  // 触发按钮 HOT 角标随选中档同步(仅 a9/b9 等 hot 档显示; 选其他档/HOT 档之间切换都要更新)
  var hotSlot = w.querySelector(".tds-fade-mode-cur-hot");
  if (hotSlot) hotSlot.innerHTML = _tdsFadeModeHotBadgeHTML(p);
  var opts = w.querySelectorAll("[data-fade-mode-opt]");
  for (var i = 0; i < opts.length; i++) {
    var on = opts[i].getAttribute("data-fade-mode-opt") === sel.value;
    if (on) opts[i].classList.add("is-active"); else opts[i].classList.remove("is-active");
    opts[i].setAttribute("aria-selected", on ? "true" : "false");
  }
}
// 触发按钮带公示 tooltip(title→站内 .term-pop, z-index 9999)。面板打开时该浮层压在面板上会挡住点击,
// 故打开期间:①收起现显示的 term-pop ②触发按钮临时挂 data-no-pop(跳过 term-pop, 不影响面板内 HOT 角标自身 tooltip);
// 关闭时恢复 data-tip(原 title 首次 hover 时被 term-pop 迁移成 data-tip, 这里按迁移后的形态还原)。
function _tdsFadeModeDdTipMute(w, mute) {
  try {
    var pops = document.querySelectorAll(".term-pop");
    for (var pi = 0; pi < pops.length; pi++) pops[pi].style.display = "none";
  } catch (e) {}
  var btn = w ? w.querySelector(".tds-fade-mode-ddb") : null;
  if (!btn) return;
  try {
    if (mute) {
      if (btn.hasAttribute("data-tip") && !btn.hasAttribute("data-ddtip")) btn.setAttribute("data-ddtip", btn.getAttribute("data-tip"));
      btn.setAttribute("data-no-pop", "");
    } else {
      btn.removeAttribute("data-no-pop");
      if (btn.hasAttribute("data-ddtip")) { btn.setAttribute("data-tip", btn.getAttribute("data-ddtip")); btn.removeAttribute("data-ddtip"); }
    }
  } catch (e) {}
}
function _tdsFadeModeDdCloseAll(except) {
  var ws = document.querySelectorAll(".tds-fade-mode-dd.is-open");
  for (var i = 0; i < ws.length; i++) {
    var w = ws[i];
    if (w === except) continue;
    w.classList.remove("is-open");
    var b = w.querySelector(".tds-fade-mode-ddb");
    if (b) b.setAttribute("aria-expanded", "false");
    var panel = w.querySelector(".tds-fade-mode-panel");
    if (panel) panel.hidden = true;
    _tdsFadeModeDdTipMute(w, false);
  }
}
function _tdsFadeModeDdToggle(w) {
  if (!w) return;
  var panel = w.querySelector(".tds-fade-mode-panel");
  var btn = w.querySelector(".tds-fade-mode-ddb");
  if (!panel || !btn) return;
  var open = !panel.hidden;
  if (open) {
    panel.hidden = true;
    w.classList.remove("is-open");
    btn.setAttribute("aria-expanded", "false");
    _tdsFadeModeDdTipMute(w, false);
    return;
  }
  _tdsFadeModeDdCloseAll(w);
  _tdsFadeModeDdSync(w);
  panel.hidden = false;
  w.classList.add("is-open");
  btn.setAttribute("aria-expanded", "true");
  _tdsFadeModeDdTipMute(w, true);
  // 小屏/贴边时把面板夹进视口(左右各留 8px), 防横向裁切(390px 不裁切)
  try {
    panel.style.left = "0"; panel.style.right = "auto";
    var wr = w.getBoundingClientRect();
    var pr = panel.getBoundingClientRect();
    var vw = window.innerWidth;
    var want = Math.min(Math.max(wr.left, 8), Math.max(8, vw - 8 - pr.width));
    panel.style.left = (want - wr.left) + "px";
  } catch (e) {}
}
function _tdsFadeModeDdInit() {
  if (window._tdsFadeModeDdInited) return;
  window._tdsFadeModeDdInited = true;
  document.addEventListener("click", function (e) {
    var t = e.target;
    if (!t || !t.closest) return;
    var btn = t.closest(".tds-fade-mode-ddb");
    if (btn) {
      e.preventDefault();
      _tdsFadeModeDdToggle(btn.closest(".tds-fade-mode-dd"));
      return;
    }
    var opt = t.closest("[data-fade-mode-opt]");
    if (opt) {
      e.preventDefault();
      var w = opt.closest(".tds-fade-mode-dd");
      var sel = w ? w.querySelector("select") : null;
      if (sel) {
        var mv = opt.getAttribute("data-fade-mode-opt");
        // 2026-11-22: 点当前已选中档时值未变, 与原生 select 行为对齐 —— 不 dispatch change(避免重复写记忆/重绘/toast)
        if (sel.value !== mv) {
          sel.value = mv;
          sel.dispatchEvent(new Event("change", { bubbles: true }));
        }
      }
      _tdsFadeModeDdCloseAll(null);
      _tdsFadeModeDdSync(w);
      return;
    }
    if (t.closest(".tds-fade-mode-panel")) return; // 面板内其它点击(折叠区展开/收起)不关闭面板
    _tdsFadeModeDdCloseAll(null);
  });
  // 程序化赋值(含既有验收脚本 sel.value= + dispatch change)后同步可见层文案/选中态
  document.addEventListener("change", function (e) {
    var t = e.target;
    if (t && t.tagName === "SELECT" && t.classList.contains("tds-fade-mode-sel")) {
      var w = t.closest ? t.closest(".tds-fade-mode-dd") : null;
      if (w) _tdsFadeModeDdSync(w);
    }
  });
  document.addEventListener("keydown", function (e) {
    if (e.key !== "Escape") return;
    if (!document.querySelector(".tds-fade-mode-dd.is-open")) return;
    _tdsFadeModeDdCloseAll(null);
    // 面板打开时 Esc 只关面板, 不连带关闭宿主弹窗(如模拟回测弹窗)
    if (e.stopImmediatePropagation) e.stopImmediatePropagation();
  });
}
function _tdsFadeModeSelectHTML(id, selectedId, withCustom, cls, title) {
  // v20260826: 渲染顺序走 _tdsFadeModeDisplayList(星多靠前/无星殿后沿用原相对序), name 已含星前缀
  var _list = (typeof _tdsFadeModeDisplayList === "function") ? _tdsFadeModeDisplayList() : _KELLY_FADE_MODE_PRESETS;
  var _selEsc = _tdsFadeModeEscHTML(title);
  // 各消费点的私有尺寸类(ov-mode-sel/home-mode-sel/sim-fade-mode-sel 等)同时挂到可见按钮, 视觉/几何与旧 select 一致
  var _extraCls = String(cls || "").replace(/\btds-fade-mode-sel\b/g, "").replace(/\s+/g, " ").trim();
  var h = '<span class="tds-fade-mode-dd" data-fade-mode-dd="1">';
  // ① 原生 select(值源/兼容层, 隐藏覆盖): 保留全部 9 档, 顺序与旧版一致
  h += '<select id="' + id + '" class="' + (cls || "tds-fade-mode-sel") + '" tabindex="-1" aria-hidden="true"' + (title ? ' title="' + _selEsc + '"' : "") + '>';
  for (var i = 0; i < _list.length; i++) {
    var p = _list[i];
    h += '<option value="' + p.id + '"' + (p.id === selectedId ? " selected" : "") + ">" + p.name + " · " + p.tagline + (p.calWarn ? " ⚠" : "") + "</option>";
  }
  if (withCustom) {
    h += '<option value="custom"' + ("custom" === selectedId ? " selected" : "") + ' disabled hidden>⚙️ 自定义(手动勾选生成)</option>';
  }
  h += "</select>";
  // ② 可见层: 触发按钮(显示当前选中名, 折叠区档位也正常显示)
  var _curP = (typeof _tdsFadeModeById === "function") ? _tdsFadeModeById(selectedId) : null;
  var _curName = _curP ? _curP.name : (selectedId === "custom" ? "⚙️ 自定义(手动勾选生成)" : (_tdsFadeModeById(_KELLY_FADE_DEFAULT_MODE) || {}).name || "");
  // 触发按钮角标(2026-11-23): ①HOT=当前选中档是 hot 档(A进攻王 a9/B均衡卡 b9)时显示, 复用 .hot-tier-badge 同款;
  // ②NEW=「更多模式」折叠升级标记(常显, 轻量药丸, hover 说明折叠收纳); 两者 flex:0 0 auto 不收缩, 390px 不裁切, 档名超长走省略号。
  h += '<button type="button" class="tds-fade-mode-ddb' + (_extraCls ? " " + _extraCls : "") + '" aria-haspopup="listbox" aria-expanded="false"' + (title ? ' title="' + _selEsc + '"' : "") + '>' +
       '<span class="tds-fade-mode-cur">' + _tdsFadeModeEscHTML(_curName) + '</span>' +
       '<span class="tds-fade-mode-cur-hot">' + _tdsFadeModeHotBadgeHTML(_curP) + '</span>' +
       '<span class="hot-new-badge tds-fade-mode-new" data-new="1" title="刚升级: 更多模式已折叠收纳">NEW</span>' +
       '<span class="tds-fade-mode-ddcaret">▾</span></button>';
  // ③ 面板: 主列表 4 档(s06/A进攻王/NEW14/B均衡卡) + 更多模式折叠区(其余 5 档, 默认收起)
  var _byId = {};
  for (var k = 0; k < _list.length; k++) _byId[_list[k].id] = _list[k];
  h += '<div class="tds-fade-mode-panel" role="listbox" hidden>';
  for (var m = 0; m < _TDS_FADE_DD_MAIN_IDS.length; m++) {
    var pm = _byId[_TDS_FADE_DD_MAIN_IDS[m]];
    if (pm) h += _tdsFadeModeOptHTML(pm, selectedId);
  }
  var extras = [];
  for (var n = 0; n < _list.length; n++) {
    if (_TDS_FADE_DD_MAIN_IDS.indexOf(_list[n].id) < 0) extras.push(_list[n]);
  }
  var moreOpen = false;
  for (var q = 0; q < extras.length; q++) { if (extras[q].id === selectedId) moreOpen = true; }
  h += '<details class="tds-fade-mode-more"' + (moreOpen ? " open" : "") + ">";
  h += '<summary class="tds-fade-mode-more-sum">' + _TDS_FADE_DD_MORE_LABEL + ' <span class="tds-fade-mode-ddcaret">▾</span></summary>';
  h += '<div class="tds-fade-mode-extra">';
  for (var x = 0; x < extras.length; x++) h += _tdsFadeModeOptHTML(extras[x], selectedId);
  h += "</div></details>";
  h += "</div></span>";
  if (!window._tdsFadeModeDdInited && typeof document !== "undefined") _tdsFadeModeDdInit();
  return h;
}
// 挂载层: 往挂载点(元素或 id)渲染下拉并绑 onchange(value)=>; 返回 select 元素(失败返回 null)。
// 注: 若宿主已有委托/change 统一绑定(如 sim 弹窗 .sim-fade-mode-sel 选择器循环), cfg.onchange 留空避免双触发。
function _tdsFadeModeSelectMount(mount, cfg) {
  cfg = cfg || {};
  var el = typeof mount === "string" ? document.getElementById(mount) : mount;
  if (!el) return null;
  var selId = cfg.id || ("tds-fade-mode-sel-" + Date.now() + "-" + Math.floor(Math.random() * 1e4));
  el.innerHTML = _tdsFadeModeSelectHTML(selId, cfg.value || _KELLY_FADE_DEFAULT_MODE, !!cfg.withCustom, "tds-fade-mode-sel" + (cfg.cls ? " " + cfg.cls : ""), cfg.title || "");
  // 2026-11-22 压缩折叠: 根节点改为 .tds-fade-mode-dd 包装, select 在包装内(不再是 firstElementChild)
  var sel = el.querySelector("select");
  if (sel && typeof cfg.onchange === "function") {
    sel.addEventListener("change", function () { cfg.onchange(sel.value, sel); });
  }
  return sel;
}
// ── localStorage 带 TTL 的读写工具(2026-08-23 用户拍板: 模式记忆不做永久保留; 同日二次拍板 TTL=18 小时,
//    覆盖隔夜——今天收盘后切的模式, 明天开盘仍在, 但不会永久滞留)──
//   存格式 = JSON.stringify({ v: <任意可序列化值>, ts: Date.now() }); 取时超时/无 ts(旧格式兼容)/解析失败 → 返回 null 并顺手清键。
//   设计为通用工具(T3-2 首页 tds_home_fade_mode / 监控卡 tds_overfit_fade_mode 直接复用), 不绑定具体 key。
//   ⚠️ 模式记忆 TTL 单一常量源 = _TDS_FADE_TTL_MS(所有调用方引用它, 不各自写 3600*1000, 防再调时长漏改)。
var _TDS_FADE_TTL_MS = 18 * 3600 * 1000;
function _tdsStoreWithTTL(key, val) {
  try { localStorage.setItem(key, JSON.stringify({ v: val, ts: Date.now() })); } catch (e) {}
}
function _tdsLoadWithTTL(key, ttlMs) {
  try {
    var raw = localStorage.getItem(key);
    if (!raw) return null;
    var o = JSON.parse(raw);
    if (!o || typeof o !== "object" || o.ts === undefined || o.ts === null) {
      // 旧格式(无 ts 字段)= 视为过期记忆, 清掉回默认(2026-08-23 用户拍板: 不做永久记忆)
      localStorage.removeItem(key);
      return null;
    }
    if (Date.now() - o.ts > ttlMs) { localStorage.removeItem(key); return null; }
    return o.v;
  } catch (e) { try { localStorage.removeItem(key); } catch (e2) {} return null; }
}
window._KELLY_FADE_LEGACY_SPECS = _KELLY_FADE_LEGACY_SPECS;
window._KELLY_FADE_FRONT_KEY_ORDER = _KELLY_FADE_FRONT_KEY_ORDER;
window._KELLY_FADE_GATE_KEY_ORDER = _KELLY_FADE_GATE_KEY_ORDER;
window._tdsFadeSpecHit = _tdsFadeSpecHit;
window._KELLY_FADE_MODE_PRESETS = _KELLY_FADE_MODE_PRESETS;
window._KELLY_FADE_ALL_KEYS = _KELLY_FADE_ALL_KEYS;
window._KELLY_FADE_DEFAULT_MODE = _KELLY_FADE_DEFAULT_MODE;
window._tdsFadeModeById = _tdsFadeModeById;
window._tdsFadeModeDisplayList = _tdsFadeModeDisplayList;
window._tdsFadeModeApply = _tdsFadeModeApply;
window._tdsFadeModeMatch = _tdsFadeModeMatch;
// 委托事件尽早绑定: 不依赖某消费点首次渲染(面板开/关、程序化赋值同步、Esc 关面板)
if (typeof document !== "undefined") _tdsFadeModeDdInit();
window._tdsFadeModeSelectHTML = _tdsFadeModeSelectHTML;
window._tdsFadeModeSelectMount = _tdsFadeModeSelectMount;
window._tdsFadeModeDdInit = _tdsFadeModeDdInit;
window._tdsFadeModeHotBadgeHTML = _tdsFadeModeHotBadgeHTML;
window._TDS_FADE_DD_MAIN_IDS = _TDS_FADE_DD_MAIN_IDS;
window._TDS_FADE_DD_MORE_LABEL = _TDS_FADE_DD_MORE_LABEL;
window._tdsStoreWithTTL = _tdsStoreWithTTL;
window._tdsLoadWithTTL = _tdsLoadWithTTL;
window._TDS_FADE_TTL_MS = _TDS_FADE_TTL_MS;

// ===== S06 · 大盘领先切换: 快照加载/按日期解析/降级状态(codex-task-20260825-001, B级用户拍板) =====
// 【单源】阈值/confirm/minhold/逐日 effective_mode 全部来自 static-site/data/kelly_mode_s06_state.json
//   (生成器 scripts/gen_kelly_mode_s06_state.py); 本文件零硬编码阈值——前端只做「日期→基座(a9/new14)→键集」,
//   禁止自算因子/阈值(§23.6 同精神: 前端不自算宇宙; §22: 多展示位共用本单源)。
// 【降级契约(可见不静默)】快照缺失/字段缺失/快照内部缺行 → _tdsS06BaseForDate 返回 ok:false(真降级),
//   各消费点必须 fail-open(该笔不拦)+ 在界面给出可见警示(计数说明原因), 绝不静默退回其他模式(handoff §五.功能5)。
//   【覆盖期外=默认兜底态(2026-09-02 用户拍板 + 2026-12-22 #413 口径统一)】日期明确超出快照覆盖期
//   (coverage_start/coverage_end 之外)时 _tdsS06BaseForDate 返回 ok:true + reason=out_of_range_fallback, 不 fail-open
//   裸放行; 消费点可见轻标注(计数>0 才显示, 覆盖期前滚归零自动消失), 不静默。兜底基座分两向:
//     · 日期晚于 coverage_end(快照最新按日行之后, 快照还没更新到的日子) = 「快照最新口径延续」——
//       用快照 current.mode(=最新按日行 effective_mode)的键集延续过滤(#413 用户拍板「不能两套口径」:
//       看到可买就应该可以仿真买, 超覆盖窗口内外口径一致; 旧口径=静态 off_base(new14), 12-21 病灶即该分叉);
//     · 日期早于 coverage_start(快照覆盖之前的老日期) = 维持旧行为 off_base 兜底(与快照起始行同为防守基座,
//       历史回测口径不动, §23.7 冻结契约)。
// 【事件】加载完成 dispatch "tds-s06-state-ready"(消费点可监听重渲染); 失败 dispatch "tds-s06-state-error"。
var _TDS_S06_MODE_ID = "s06";
var _TDS_S06_STATE_URL = "./data/kelly_mode_s06_state.json";
var _tdsS06State = null;         // 快照本体(null=尚未成功加载)
var _tdsS06LoadErr = null;       // 最近一次加载失败原因(可见降级提示用)
var _tdsS06Promise = null;       // 单例加载 promise(防四消费点并发重复拉)
var _tdsS06ByDate = null;        // date(YYYYMMDD)->daily 行 映射(加载后建)
var _tdsS06FiltersCache = null;  // baseId -> 58 键布尔 filters(惰性构建共享, 只读勿改)
function _tdsS06NormalizeDate(d) {
  if (d === null || d === undefined) return "";
  return String(d).replace(/[^0-9]/g, "");   // 兼容 YYYYMMDD 与 YYYY-MM-DD 两种来源格式
}
function _tdsS06StateEnsure() {
  if (_tdsS06Promise) return _tdsS06Promise;
  var fetchFn = typeof fetchJSON === "function" ? fetchJSON : null;   // fetchJSON 自带备站 fallback(app.js)
  _tdsS06Promise = (fetchFn ? fetchFn(_TDS_S06_STATE_URL) : fetch(_TDS_S06_STATE_URL).then(function (r) {
    if (!r.ok) throw new Error("HTTP " + r.status);
    return r.json();
  })).then(function (d) {
      if (!d || !Array.isArray(d.daily) || !d.daily.length || typeof d.threshold !== "number"
          || !d.on_base || !d.off_base) {
        _tdsS06LoadErr = "快照字段缺失/为空";
        try { window.dispatchEvent(new CustomEvent("tds-s06-state-error", { detail: _tdsS06LoadErr })); } catch (e) {}
        return null;
      }
      _tdsS06State = d;
      _tdsS06ByDate = {};
      for (var i = 0; i < d.daily.length; i++) _tdsS06ByDate[_tdsS06NormalizeDate(d.daily[i].date)] = d.daily[i];
      try { window.dispatchEvent(new CustomEvent("tds-s06-state-ready")); } catch (e) {}
      return d;
    })
    .catch(function (err) {
      _tdsS06LoadErr = (err && err.message) ? ("快照加载失败: " + err.message) : "快照加载失败";
      try { window.dispatchEvent(new CustomEvent("tds-s06-state-error", { detail: _tdsS06LoadErr })); } catch (e) {}
      return null;
    });
  return _tdsS06Promise;
}
// 健康度速查(消费点渲染警示条用): loaded/err/覆盖期/current{date,mode,since}/threshold 等元信息
function _tdsS06Status() {
  var _sn = _tdsS06State || {};
  var _onId = _sn.on_base || "a9";      // 快照单源 on/off base(§22); 未加载时仅展示回退 a9/new14, 判定链不依赖
  var _offId = _sn.off_base || "new14";
  var _nOn = (_tdsFadeModeById(_onId) || {}).name;
  var _nOff = (_tdsFadeModeById(_offId) || {}).name;
  var _cbId = _tdsS06State ? _tdsS06ContinuationBaseId() : null;   // #413 超覆盖兜底延续基座(≠off_base)
  var _nCb = _cbId ? ((_tdsFadeModeById(_cbId) || {}).name || _cbId) : null;
  return {
    modeId: _TDS_S06_MODE_ID,
    loading: !!_tdsS06Promise && !_tdsS06State && !_tdsS06LoadErr,
    loaded: !!_tdsS06State,
    err: _tdsS06LoadErr,
    coverageStart: _tdsS06State ? _tdsS06State.coverage_start : null,
    coverageEnd: _tdsS06State ? _tdsS06State.coverage_end : null,
    current: _tdsS06State ? _tdsS06State.current : null,
    onBaseId: _onId,       // 快照 on_base 单源 id(历史基座/换基座后自动跟随, 消费点不再硬编码 a9/new14)
    offBaseId: _offId,     // 快照 off_base 单源 id(兜底过滤建成员集用, §22)
    onBaseName: _nOn || _onId,
    offBaseName: _nOff || _offId,
    contBaseId: _cbId,     // #413: 超覆盖兜底=快照最新口径延续(current.mode), 消费点展示「口径为快照延续」用
    contBaseName: _nCb || _nOff || _offId
  };
}
// 核心: 日期 → 生效基座。ok:false 时 reason ∈ not_loaded/load_err/no_row(真降级, 消费点 fail-open + 可见提示)
// ok:true 含 out_of_range_fallback / bad_mode_fallback(覆盖期外 或 快照基座未识别, 2026-09-02 §23.15):
//   不再 fail-open 裸放行, 改按兜底基座过滤 —— 覆盖期外/基座未知 = 默认兜底态(用户拍板)。
//   no_row 与 out_of_range_fallback 区分: 覆盖期边界缺失(无法判定)或日期落在覆盖期内但缺行 = 快照内部异常 → no_row(fail-open);
//   明确"日期 < coverage_start 或 > coverage_end" = out_of_range_fallback(兜底过滤, 不裸放行):
//     · > coverage_end(晚于最新按日行) = 快照最新口径延续(_tdsS06ContinuationBaseId, #413 2026-12-22 用户拍板);
//     · < coverage_start(早于覆盖起始) = off_base 旧行为(历史口径不动, §23.7);
//   快照某日 effective_mode 非当前主键集(a9/new14, 如历史基座 new15 或未知值) = bad_mode_fallback(兜底过滤, 不裸放行)。
// #413 超覆盖兜底=快照最新口径延续(2026-12-22 用户拍板「不能两套口径」):
//   12-21 病灶——18:09 快照仍 12-18 版(coverage_end=20261218), 当日信号 20261221 走旧 off_base=new14 过滤,
//   与当晚 20:35 快照重生(基座 a9)定档分叉 =「可买」与「仿真买」两套口径。改为延续 current.mode 后,
//   快照重生前后同一基座, 窗口内外口径一致(看到可买=可以仿真买)。三级退化链(逐级校验预设键集存在才用,
//   快照坏数据 fail-safe 回旧行为, 绝不白屏/JS 崩):
//     ① current.mode(生成器单源: 最新日生效基座 + 连续生效起始, 与最新按日行 effective_mode 同源一致);
//     ② 按日行末行 effective_mode(current 缺失/坏数据时兜底);
//     ③ off_base(快照字段, 旧行为最后防线)。
function _tdsS06ContinuationBaseId() {
  if (!_tdsS06State) return null;
  var _cm = (_tdsS06State.current && _tdsS06State.current.mode) || null;
  var _lm = (Array.isArray(_tdsS06State.daily) && _tdsS06State.daily.length)
    ? _tdsS06State.daily[_tdsS06State.daily.length - 1].effective_mode : null;
  var _p;
  if (_cm && (_p = _tdsFadeModeById(_cm)) && Array.isArray(_p.keys)) return _cm;
  if (_lm && (_p = _tdsFadeModeById(_lm)) && Array.isArray(_p.keys)) return _lm;
  return _tdsS06State.off_base;
}
function _tdsS06BaseForDate(dateStr) {
  var nd = _tdsS06NormalizeDate(dateStr);
  if (!_tdsS06State) return { ok: false, reason: _tdsS06LoadErr ? "load_err" : "not_loaded" };
  var row = _tdsS06ByDate ? _tdsS06ByDate[nd] : null;
  if (!row) {
    var cs = _tdsS06NormalizeDate(_tdsS06State.coverage_start), ce = _tdsS06NormalizeDate(_tdsS06State.coverage_end);
    var outOfRange = (cs && nd < cs) || (ce && nd > ce);
    if (!outOfRange) return { ok: false, reason: "no_row" };
    if (ce && nd > ce) return { ok: true, base: _tdsS06ContinuationBaseId(), reason: "out_of_range_fallback" };  // #413: 快照最新口径延续(见 _tdsS06ContinuationBaseId 头注)
    return { ok: true, base: _tdsS06State.off_base, reason: "out_of_range_fallback" };  // 覆盖期之前: off_base 旧行为(历史口径不动, §23.7)
  }
  var base = row.effective_mode;
  if (base !== "a9" && base !== "new14") {
    // §23.15 修复(2026-09-02, 生产事故根治): 快照基座非当前主键集(a9/new14)——如换基座前旧快照含 new15,
    //   或快照版本错配出现未知基座——一律不再 fail-open 裸放行(裸放行=十几年信号不过滤=残缺过滤事故,
    //   用户曾见「3972 笔没能读到」警示 + 收益率口径失真)。改为兜底过滤:
    //   ①该基座在 _KELLY_FADE_MODE_PRESETS 有键集定义(历史合法基座, 如 new15) → 按原键集过滤, 还原当时设计;
    //   ②完全未知 → 按快照 off_base 字段(单源)兜底过滤。
    //   语义: 快照内含历史/未知基座 ≠ 判定读不出, 是设计兜底; 仅快照本体缺失/字段缺才 ok:false(真降级 fail-open)。
    var pLegacy = (typeof _tdsFadeModeById === "function") ? _tdsFadeModeById(base) : null;
    if (pLegacy && Array.isArray(pLegacy.keys)) {
      return { ok: true, base: base, decisionDate: row.decision_date, sizeSpread: row.size_spread, reason: "bad_mode_fallback" };
    }
    return { ok: true, base: _tdsS06State.off_base, reason: "bad_mode_fallback" };
  }
  return { ok: true, base: base, decisionDate: row.decision_date, sizeSpread: row.size_spread };
}
// 日期 → 该日生效基座的 58 键布尔 filters(共享只读对象; 不可用返回 null=调用方 fail-open)
function _tdsS06FiltersForDate(dateStr) {
  var r = _tdsS06BaseForDate(dateStr);
  if (!r.ok) return null;
  if (!_tdsS06FiltersCache) _tdsS06FiltersCache = {};
  var f = _tdsS06FiltersCache[r.base];
  if (!f) {
    f = {};
    for (var i = 0; i < _KELLY_FADE_ALL_KEYS.length; i++) f[_KELLY_FADE_ALL_KEYS[i]] = false;
    var p = _tdsFadeModeById(r.base);
    if (p && Array.isArray(p.keys)) for (var j = 0; j < p.keys.length; j++) f[p.keys[j]] = true;
    _tdsS06FiltersCache[r.base] = f;
  }
  return f;
}
// 日期 → 该日生效基座的 keys 数组(memberSet 型消费点用; 不可用返回 null)
function _tdsS06KeysForDate(dateStr) {
  var r = _tdsS06BaseForDate(dateStr);
  if (!r.ok) return null;
  var p = _tdsFadeModeById(r.base);
  return (p && Array.isArray(p.keys)) ? p.keys : null;
}
// §21/§23.9 三档互证公示文案(下拉 title 等; 数值须与 gen_kelly_mode_s06_state.py 逐位一致, 机检把关)
function _tdsS06Tooltip() {
  return [
    "【是什么】S06 不是固定勾键组合, 是按大盘风格自动换基座(快照覆盖 2010-02-01 起): 每天收盘算「中证100020日涨幅 − 沪深300 20日涨幅」,",
    "2014-11-13 前中证1000 无数据源, 用同构价差「中证500 20日涨幅 − 沪深300 20日涨幅」代理判定(方案2, 消灭 2011~2014 老信号永久兜底);",
    "小于 -3.524%(2016-2020 选段 q30 冻结阈值)说明小盘显著跑输 → 次日切 A 进攻王(进攻基座); 否则次日回到 NEW14·14键(防守兜底)。",
    "T 日收盘判定 T+1 生效; A 持有天数=生效交易日数(进入当日计 1, 其后每个交易日递增, 无论当日是否继续命中);",
    "从 A 退出需「连续 15 个交易日破坏」且「持满 10 个交易日」同时满足——持续非命中时最多 15 个交易日必切出, 不会锁死。",
    "【什么时候用】想检验「大小盘风格切换能否自动选对基座」时选它; 默认档仍是 NEW 14键不受影响。",
    "【举例】2026-06-08 收盘差值 -4.049% < -3.524% → 6-09 起生效 A 进攻王, 该段持续到 7-06、因 premise 连续 15 日未破于 7-07 切回防守;",
    "2026-07-14 收盘差值 -5.049% 已破位但按 T+1 时序当日仍 NEW14, 7-15 起生效 A 进攻王至 8-28, 8-28 收盘未破 → 8-31 切回 NEW14 至今; 2026-04-27 差值 +1.687% 未破阈值 → 4-28 生效 NEW14(3-24 进入的 A 段结束)。",
    "【对照数据(同引擎验证段 2021 起, 2026-08-26 held 口径修复后重跑)】S06 净利 +100,572 高于静态 NEW14+1 的 +83,718; 但最大回撤 -3,811 略深于其 -3,550,",
    "强平口径 +82,762 亦略逊 — 未过完整风格周期检验, 实验可选档非实盘结论。"
  ].join("\n");
}
window._TDS_S06_MODE_ID = _TDS_S06_MODE_ID;
window._TDS_S06_STATE_URL = _TDS_S06_STATE_URL;
window._tdsS06StateEnsure = _tdsS06StateEnsure;
window._tdsS06Status = _tdsS06Status;
window._tdsS06BaseForDate = _tdsS06BaseForDate;
window._tdsS06ContinuationBaseId = _tdsS06ContinuationBaseId;
window._tdsS06FiltersForDate = _tdsS06FiltersForDate;
window._tdsS06KeysForDate = _tdsS06KeysForDate;
window._tdsS06Tooltip = _tdsS06Tooltip;
window._tdsS06NormalizeDate = _tdsS06NormalizeDate;
// ===== S06+1(2026-08-29 用户拍板形态乙观察档): 判定核心 = S06 基座 + 仅 K=1 剔 rating_high =====
// 单一事实源: 四消费点(lab 信号凯利页/sim 弹窗/首页 AI建议/监控卡)在「候选池收集/每日 top-K 之前」统一调用
// _tdsS06P1StripHigh(modeId, k) 判定是否要剔; 返回 true = 当前模式是 s06p1 且 K===1 → 把 rating_high 对应行
// 从候选集剔除(让 mid/low 递补), K=2/3/4 返回 false(与 S06 基线 Δ=0 逐位一致)。禁止在各消费点写死逻辑副本
// (§22 一致性), 改口径只改本函数。
function _tdsS06P1StripHigh(modeId, k) {
  return modeId === "s06p1" && k === 1;
}
// §21/§23.9 三档互证公示文案(s06p1 单源; 数字须与 /tmp/s06p1_report.txt 形态乙节逐位一致)
function _tdsS06P1Tooltip() {
  return [
    "【是什么】S06+1 不是新基座, 是 S06 大盘领先动态切换的附加观察规则: 在 S06 基座上,「仅当仓位控制 K=1」时把候选池里的高评级(rating_high)信号剔除, 让中/低评级递补; K=2/3/4 时完全不动(数字与 S06 基线逐位一致)。",
    "【为什么做】只在高评级历史走弱、而 K=2/3/4 高评级历史为正的档位试: K=1 时高评级全时间窗口/全模式历史走弱(近1年高评级负贡献), K=2 高评级 130笔 +28,944 / K=3 +20,005 均为正 —— 即「高评级信号整体不差, 但当只买当天最优 1 个时选到它反而走弱」, 故只在 K=1 这一档剔除观察。",
    "【什么时侯用】K=1 档想做「S06 基座但 K1 不选高评级」观察试验时选它; 默认仍 S06 不受影响; K 切到 2/3/4 时本档规则自动失效(与 S06 完全一致)。",
    "【对照数字(务虚观察档, /tmp/s06p1_report.txt 形态乙)】K=1 全史 S06 +1,950,519 → S06+1 +1,958,983(剔 20 笔, Δ+8,464 约 +0.4pp); 近1年 +292,928 → +301,306(Δ+8,378 约 +0.8pp); 全部窗口近3/5/10年 Δ 均 +8,464、近1年 +8,378; K=2/3/4 Δ=0 完全等于 S06 基线。",
    "【诚实标注】样本量小(仅剔 20 笔)、让位依赖每日排序非独立同分布 → 观察档非实盘结论; 净赚来自「少亏」非「多赚」(剔 high 70笔 -9,488 → 递补 50笔 -1,024)。"
  ].join("\n");
}
window._tdsS06P1StripHigh = _tdsS06P1StripHigh;
window._tdsS06P1Tooltip = _tdsS06P1Tooltip;
// 枯竭 chip S06 口径尾注(§22 文案单源, reviewer P2 F1 举一反三下沉): 选 S06(dynamic)时判定按日期在
// A进攻王/NEW14 两基座间切换, 与 chip 内置「NEW14 默认过滤」静态口径文案不符 → 消费点(app.js 首页两处 +
// lab 凯利区)统一取本函数覆盖; 非 S06 态消费点不调用, 内置默认口径渲染零变化。
function _tdsS06CaliberNote() {
  return "(口径: S06 动态基座·按日切 A进攻王/NEW14 过滤下实时统计; 72% 为 NEW14 全史统计仅作参考)";
}
window._tdsS06CaliberNote = _tdsS06CaliberNote;

// ===== v1.1.5(2026-08-24) 「连续 N 日无放行」枯竭提示(纯展示层, 单源在此; 消费点=首页 AI 建议区 + lab 凯利区信号区) =====
// 【数据源】overfit_monitor.json 的 recent 块(T3-2 已建产物字段, 后端 overfit_monitor.py build_recent_block,
//   近 RECENT_DAYS=340 个交易日逐信号明细: d=signal_date / s=signal / t=track_score(null=未入样) /
//   k=命中键"|"join(v1.1.2 四档口径) / tier)。零新增后端任务, 纯复用现有产物(每晚 21:40 随监控卡打点更新)。
//   老版 json 无 recent 块 → 静默不显示(优雅降级), 不报错不占位。
// 【放行定义】与首页 AI 建议/凯利回测同链口径(§22): 买入类信号(buy/buy_aux/buy_special(+filtered)/buy_backup)
//   × 已入样(t≠null, 等价 _bt_in_universe 回测入样判定, 前端不自算宇宙 §23.6) × 当前默认模式(s06 动态组合/new14 静态键集)键集
//   与该信号命中键集(k)无交集=未被任何降亏键拦下。
// 【防前视声明】本提示为「截至最新交易日的累计状态 + mine30 静态历史统计」纯展示, 零时变判定/零切换规则,
//   不含任何未来信息(§5.1⑥ 自查通过)。
var _TDS_DROUGHT_THRESHOLD = 20;   // N≥20 才显示(≈年均触发 2.4 次, mine30 §五)
var _TDS_DROUGHT_LONG = 40;        // N≥40 追加历史长度对照句(≈一年一遇, mine30 §五)
var _TDS_BUY_SIGNAL_SET = { buy: 1, buy_aux: 1, buy_special: 1, buy_special_filtered: 1, buy_backup: 1 };
var _tdsRecentBlockPromise = null;
// 共享获取器: overfit_monitor.json recent 块(app.js 监控卡/lab 凯利区共用一个 promise 防 27MB 双拉; 失败 resolve null)
function _tdsFetchRecentBlock(fetchFn) {
  if (_tdsRecentBlockPromise) return _tdsRecentBlockPromise;
  var _f = fetchFn || (typeof fetchJSON === "function" ? fetchJSON : null);
  _tdsRecentBlockPromise = (_f ? _f("./data/overfit_monitor.json") : Promise.reject(new Error("no fetch")))
    .then(function (d) { return (d && d.recent && Array.isArray(d.recent.rows)) ? d.recent : null; })
    .catch(function () { return null; });
  return _tdsRecentBlockPromise;
}
// 计算: 截至 latest 的连续无放行买入信号交易日数 N。
// recent={rows:[{d,s,t,k,...}], latest} / modeKeys=当前模式键数组(默认取 s06 动态/new14 预设 keys);
//   S06(2026-08-25 codex-task-001): 也接受「日期→键集」函数(per-date 动态基座口径, 与首页判定链同源 §22),
//   函数对某日期返回 []/null = 该日视为无键不拦(fail-open 同语义)。
// 返回 {n, latest, window} 或 null(rows 缺失/空)。n 封顶=窗口内交易日数(全窗口无放行时)。
function _tdsComputeDrought(recent, modeKeys) {
  try {
    if (!recent || !Array.isArray(recent.rows) || !recent.rows.length) return null;
    var staticKeys = Array.isArray(modeKeys) ? modeKeys : null;
    // 按日期聚合「该日是否有放行买入信号」+ 收集交易日序列
    var dayHasPass = {};
    for (var i = 0; i < recent.rows.length; i++) {
      var r = recent.rows[i];
      if (!r || !r.d || !_TDS_BUY_SIGNAL_SET[r.s]) continue;      // 仅买类参与放行判定
      if (r.t == null) continue;                                   // 未入样(无跟踪分)不算放行
      var keys = staticKeys;
      if (!staticKeys && typeof modeKeys === "function") {         // s06 per-date 键集
        var kd = modeKeys(r.d);
        keys = Array.isArray(kd) ? kd : [];
      }
      var hit = (typeof r.k === "string" && r.k) ? r.k.split("|") : [];
      var blocked = false;
      for (var j = 0; j < hit.length; j++) { if (keys.indexOf(hit[j]) >= 0) { blocked = true; break; } }
      if (!blocked) dayHasPass[r.d] = true;                        // 未命中任一默认键=放行
    }
    var seen = {};
    var allDays = [];
    for (var m = 0; m < recent.rows.length; m++) {
      var dd = recent.rows[m] && recent.rows[m].d;
      if (dd && !seen[dd]) { seen[dd] = 1; allDays.push(dd); }
    }
    if (!allDays.length) return null;
    allDays.sort();
    var latest = (recent.latest && seen[recent.latest]) ? recent.latest : allDays[allDays.length - 1];
    var idxLatest = allDays.indexOf(latest);
    if (idxLatest < 0) return null;
    var n = 0;
    for (var b = idxLatest; b >= 0; b--) {
      if (dayHasPass[allDays[b]]) break;
      n++;
    }
    return { n: n, latest: latest, window: allDays.length };
  } catch (e) { return null; }
}
// 文案生成(N≥阈值才返回 HTML; 数字全部来自 mine30(docs/kelly/analysis/new14-default-challenge-mine30-20260824.md §五), 零编造)
// caliberNote(可选, 2026-08-25): 口径尾注覆盖(如 s06 动态基座时由调用方传入动态口径说明, 防文案与实际判定口径不符 §21)
function _tdsDroughtChipHtml(info, caliberNote) {
  if (!info || !(info.n >= _TDS_DROUGHT_THRESHOLD)) return "";
  var base = "已连续 <b>" + info.n + "</b> 个交易日无放行信号 · 历史上类似枯竭结束后 3 个月约 <b>72%</b> 为正, 常由下跌触发放行";
  var src = caliberNote || "(口径: 默认过滤(s06/v1.1.7 起)下实时统计; 72%=mine30 全史 37 次≥20 交易日枯竭恢复后 26/36 为正)";
  var longNote = info.n >= _TDS_DROUGHT_LONG
    ? " · 本轮已超历史上多数枯竭长度(≥40 交易日共 13 次、≥60 日 10 次、最长 484 日)"
    : "";
  var tip = "信号枯竭提示(v1.1.5 新增, 纯展示层): 当前默认过滤组合下连续无放行买入信号的交易日数。" +
    "【白话】NEW14 是防守反击刀——长时间不开枪、只开高置信度的枪, 枯竭是它的常态运作方式而非异常" +
    "(全史 ≥20 交易日枯竭 37 次≈年均 2.4 次)。【场景】看到本提示不必恐慌: 历史上类似枯竭结束后 3 个月约 72% 为正," +
    "且最肥的反弹全部紧随大跌(报复性信号簇正是 NEW14 高净利的来源形态)。【1:1】2026-07-21 起 NEW14 进入本轮枯竭," +
    "至 08-21 已 23 个交易日(mine30 实测), 与本提示实时数字同源可对照。【数据源】overfit_monitor.json recent 明细块" +
    "(近 340 交易日逐信号打标, 放行=买入类×已入样×未命中当前模式键); 历史统计=mine30 报告 §五。";
  return '<span class="sig-drought-chip tds-drought-chip" data-no-pop="" data-tip="' + tip.replace(/"/g, "&quot;") + '" title="">' +
    '⏳ ' + base + longNote + ' <span style="opacity:.75;font-size:.92em">' + src + '</span>' +
    '</span>';
}
window._TDS_DROUGHT_THRESHOLD = _TDS_DROUGHT_THRESHOLD;
window._tdsFetchRecentBlock = _tdsFetchRecentBlock;
window._tdsComputeDrought = _tdsComputeDrought;
window._tdsDroughtChipHtml = _tdsDroughtChipHtml;

// ===== G/H/I 强平日 real 通路共享核(2026-08-30, §22 防 app.js/lab.js 双份实现漂移) =====
// 用途: 首页模拟回测弹窗(_kkellyGhiHoldCap 强平日) 与 lab 凯利弹窗(_kkellyAihlineRealizeReal) 共用同一实现,
// 保证 G/H/I 强平卖出按 accum_nav_map 真实净值重算盈亏, 两处数字逐位一致。
// 口径 = lab.js _kkellyAihlineRealizeReal 同款(FEE_MAIN: 买 0.00005/卖 0.001/min0.1 + 印花税0 + 沪0.00001过户费
// + ORIG_SLIPPAGE 0.001 还原 close 加回测费), nav 缺失=硬报错标缺价(禁 b1 兜底, 用户铁律)。
// 自含依赖: 不引用 lab.js 内部函数(避免跨文件耦合), 全部重实现保持一致。
// 缺价计数统一挂 window.__gih_missing_px_(与 lab.js _kellyAihlineRealizeReal 共用同一点, 便于监控/排查)
function _gihIsShEtf(code) {
  return code && (code.indexOf("51") === 0 || code.indexOf("58") === 0);
}
function _gihDaySpan(bd, sd) {
  if (!bd || !sd || sd < bd) return 0;
  var d1 = new Date(+bd.slice(0, 4), +bd.slice(4, 6) - 1, +bd.slice(6, 8));
  var d2 = new Date(+sd.slice(0, 4), +sd.slice(4, 6) - 1, +sd.slice(6, 8));
  return Math.max(Math.round((d2 - d1) / 86400000), 0);
}

function _gihNavFetchFn() {
  return (typeof fetchJSON === "function") ? fetchJSON : function (u, t) {
    return fetch(u, { signal: AbortSignal.timeout(t || 15000) }).then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); });
  };
}

// 全量 accum_nav_map.json 加载器(保留: 回测本地源/对账对象/线上回退兜底, §23.7 新增不改旧)。
// 2026-09-17 懒加载改造: 旧守卫 `if (window._kkellyRealNav)` 改为 `if (window._kkellyRealNavFull)`——
// 懒加载下 map 可能是「部分 code 已合并」的半成品, 旧守卫会短路导致后续 code 永不拉全量(failed 无限重试类)。
// 全量加载成功才置 _kkellyRealNavFull=true, 用于 _kkellyNavCodeStatus 区分「全量缺 code=真缺口」。
function _gihRealNavEnsure() {
  if (window._kkellyRealNavFull) return Promise.resolve(true);
  if (window._kkellyRealNavPromise) return window._kkellyRealNavPromise;
  // 2026-09-17 弱网卡死根治(sigkelly-webslow-y1-not-render 第2/3步): ①失败冷却 60s——nav 失败后单例清空,
  //   下一轮 recompute 若立刻重发会把 R2→./data→fetchJSON 重试 整条链再吃一遍(旧最坏 480s/轮);
  //   冷却期内直接 resolve(false) 不发网络, 冷却过后才允许重试。②R2 直链超时 120s→15s(与 fetchJSON 默认一致),
  //   失败兜底仍由两条 catch 串行承担(单轮最坏降至 ~60s)。
  if (window._kkellyRealNavFailAt && (Date.now() - window._kkellyRealNavFailAt) < 60000) {
    return Promise.resolve(false);
  }
  var urls = ["https://ss.fx8.store/r2/data/accum_nav_map.json", "./data/accum_nav_map.json"];
  var fetchFn = _gihNavFetchFn();
  window._kkellyRealNavPromise = fetchFn(urls[0], 15000)
    .catch(function () { return fetchFn(urls[1], 15000); })
    .then(function (d) {
      window._kkellyRealNav = (d && typeof d === "object") ? d : null;
      window._kkellyRealNavFull = !!window._kkellyRealNav;
      window._kkellyRealNavPromise = null;
      window._kkellyRealNavFailAt = 0;
      return true;
    })
    .catch(function () {
      window._kkellyRealNavPromise = null;
      window._kkellyRealNavFailAt = Date.now();  // 失败冷却起点(60s)
      return false;
    });
  return window._kkellyRealNavPromise;
}

// per-ETF 净值懒加载(2026-09-17 拍板): 并行拉 accum_nav/{code}.json 合并进 window._kkellyRealNav。
// 值 = 该 code 的 {YYYYMMDD: accum_nav}(与全量 maps[code] 同一对象, 逐位一致 §5.4⑦)。
// 主要入口 = lab _kellyNavWarmup(codes) / app _simRenderOnce / _simRenderNetassetChart 三处,
// 后两者经 common 挂载的 window._kkellyRealNavEnsureCodes 调用(与 lab@_kellyRealNavEnsure 共用单例)。
// 失败冷却阈值(单点): per-ETF 拉取失败后 60s 内不重拉(防 480s/轮旧病), 到期后可重试。
window._kkellyNavRetryCooldown = 60000;
window._kkellyRealNavEnsureCodes = function (codesArr) {
  if (!codesArr || !codesArr.length) return Promise.resolve(true);
  if (!window._kkellyRealNav) window._kkellyRealNav = {};
  if (!window._kkellyNavFailedCodes) window._kkellyNavFailedCodes = {};
  if (!window._kkellyNavInflight) window._kkellyNavInflight = {};
  var COOLDOWN = window._kkellyNavRetryCooldown || 60000;
  var now = Date.now();
  var baseUrl = window._kkellyNavBaseUrl || "https://ss.fx8.store/r2/accum_nav/";
  var fallbackBase = window._kkellyNavFallbackBase || "./data/accum_nav/";
  var fetchFn = _gihNavFetchFn();
  var jobs = [];
  var seen = {};
  for (var i = 0; i < codesArr.length; i++) {
    var code = String(codesArr[i]);
    if (!code || seen[code]) continue;
    seen[code] = 1;
    if (window._kkellyRealNav[code]) continue;                                   // 已合并(含空 dict=合法空数据)
    var failAt = window._kkellyNavFailedCodes[code];
    if (failAt && (now - failAt) < COOLDOWN) continue;                           // 冷却期不重拉(防 480s/轮旧病)
    if (window._kkellyNavInflight[code]) { jobs.push(window._kkellyNavInflight[code]); continue; }  // 并发去重
    var job = fetchFn(baseUrl + code + ".json", 15000)
      .catch(function () { return fetchFn(fallbackBase + code + ".json", 15000); })
      .then(function (d) {
        if (d && typeof d === "object" && !Array.isArray(d)) {
          window._kkellyRealNav[code] = d;
          delete window._kkellyNavFailedCodes[code];
          return true;
        }
        throw new Error("bad nav payload");
      })
      .catch(function () {
        window._kkellyNavFailedCodes[code] = Date.now();                        // 该 code 失败冷却起点(60s)
        return false;
      })
      .then(function (r) { delete window._kkellyNavInflight[code]; return r; });
    window._kkellyNavInflight[code] = job;
    jobs.push(job);
  }
  if (!jobs.length) return Promise.resolve(true);
  return Promise.all(jobs).then(function (rs) {
    for (var j = 0; j < rs.length; j++) if (rs[j] !== true) return false;
    return true;
  });
};

// 单 code 三态(2026-09-17 懒加载门控): loaded=该 code 已合并 / failed=全量缺此 code 或单文件拉取失败 /
// pending=尚在拉取或未请求(时序窗口)。_gihRealizeRealForce 据此区分「时序窗口跳过」vs「真缺口计数」,
// 防懒加载下两个新 bug:①某 code 未及时载入被误吞为时序窗口(应计数却跳过)②零件齐全反而误计缺价(应跳过却计数)。
window._kkellyNavCodeStatus = function (code) {
  if (!code) return "pending";
  if (window._kkellyRealNav && window._kkellyRealNav[code]) return "loaded";
  if (window._kkellyRealNavFull) return "failed";                              // 全量已载且无此 code = 真缺口
  if (window._kkellyNavFailedCodes && window._kkellyNavFailedCodes[code]) return "failed";
  return "pending";
};

// 失败冷却可重试判定(2026-09-17 F1 根治): 某 code 的 per-ETF 拉取失败且冷却已到期仍未 load → true。
// 消费方(lab _kellyNavWarmup / app _simRenderOnce·_simRenderNetassetChart)据此补一次 ensureCodes 再发动,
// 自愈瞬时网络失败, 防「冷却形同虚设 → 整场永久缺价」退化(此前 failed 也算 settled, 每轮短路无人再拉)。
// 仅认 per-ETF 失败(_kkellyNavFailedCodes 有记录), 不认「全量已载且无此 code」的真缺口(全量权威, 重试无益)。
window._kkellyNavRetryable = function (codesArr) {
  if (!codesArr || !window._kkellyNavFailedCodes || !window._kkellyRealNavEnsureCodes) return false;
  var now = Date.now();
  var cooldown = window._kkellyNavRetryCooldown || 60000;
  for (var i = 0; i < codesArr.length; i++) {
    var c = String(codesArr[i]);
    var t = window._kkellyNavFailedCodes[c];
    if (t && (now - t) >= cooldown && !(window._kkellyRealNav && window._kkellyRealNav[c])) return true;
  }
  return false;
};

// 与 lab.js _kkellyAihlineRealizeReal() 同款口径的 strong-day 重算; 返回 {pr, rp, hd, sell_price, flag}
// flag: "nav_missing"=该强平日真实净值缺失(数据异常), "no_buy_price", "buy_zero" 等异常返回 pr=null 表示缺价不计入统计
// feeCfg(可选, 2026-08-30): 传入=按自定义 5 参数费率档重算(首页 sim 弹窗用户费率); 不传=保持 FEE_MAIN 现状逐位不变(lab 卡面权威口径, 验收硬项)。
function _gihRealizeRealForce(sel, dt, feeCfg) {
  var px = null;
  var code = sel && sel.etf_code ? String(sel.etf_code) : "";
  // 单 code 三态门控(2026-09-17 懒加载): loaded=取价; pending=时序窗口(跳过计数); failed=真缺口(计数)。
  // 缺 etf_code 时退化为「全量已载=缺口 / 未载=时序」, 与旧全局 navReadyNow 语义逐字对齐。
  var codeStatus = window._kkellyRealNavFull ? "failed" : "pending";
  if (code) {
    codeStatus = window._kkellyNavCodeStatus(code);
    if (codeStatus === "loaded" && window._kkellyRealNav[code]) {
      px = window._kkellyRealNav[code][dt];
    }
  }
  if (px == null || !isFinite(px) || px <= 0) {
    // 2026-08-30 用户铁律(b0/b1 已废除): 真实价缺失=数据异常, 硬报错+当日监控——不许 b1 估算兜底, pr=null 标记 nav_missing
    if (codeStatus === "pending") {
      // 2026-09-17 时序门控(fix-gih-nav-ready-gate): nav 尚在预热/未就绪=时序窗口(非真数据缺口),
      //   跳过硬报错与 __gih_missing_px_ 计数, 防时序窗口每笔强平误污染监控; 口径不变仍返回 nav_missing(「— 缺价」红字口径不动)。
      //   (懒加载细化: 单 code 尚在拉取/未请求=pending; 拉取失败=ded 进 failed 走下方计数, 不再被误吞为时序窗口。)
      return { pr: null, rp: null, hd: _gihDaySpan(sel && sel.buy_date, dt), flag: "nav_missing", sell_price: 0 };
    }
    // 计数点与 lab.js _kellyAihlineRealizeReal 同挂 window.__gih_missing_px_, 单点监控两展示位共用
    // (failed=单文件拉取失败/全量缺 code; loaded 但缺该 dt=数据异常, 均计为真缺口)
    try {
      window.__gih_missing_px_ = (typeof window.__gih_missing_px_ === "number" ? window.__gih_missing_px_ : 0) + 1;
      if (typeof console !== "undefined" && console.error) {
        console.error("[__gih_missing_px_] 强平日真实价缺失(数据异常): etf_code=" + (sel && sel.etf_code) + " buy_date=" + (sel && sel.buy_date) + " force_date=" + dt);
      }
    } catch (e) { /* 监控计量失败不影响业务 */ }
    return { pr: null, rp: null, hd: _gihDaySpan(sel && sel.buy_date, dt), flag: "nav_missing", sell_price: 0 };
  }
  var bp = sel.buy_price || 0;
  if (bp <= 0) return { pr: 0, rp: 0, hd: _gihDaySpan(sel && sel.buy_date, dt), flag: "no_buy_price", sell_price: 0 };

  var KELLY_ORIG_SLIPPAGE = 0.001; // 还原 close 加回测费(记录 buy_price 含的 FEE_MAIN 滑点, 与费率档无关, 固定)
  var closeBuy = bp / (1 + KELLY_ORIG_SLIPPAGE);
  var amt = sel.amount || 0;
  var fc = feeCfg || null;
  var c = (fc && fc.commission_rate != null) ? fc.commission_rate : 0.00005;   // 佣金率: 默认 FEE_MAIN 万0.5
  var s = (fc && fc.slippage != null) ? fc.slippage : 0.001;                    // 滑点: 默认 FEE_MAIN 千1
  var minC = (fc && fc.min_commission != null) ? fc.min_commission : 0.1;      // 最低佣金: 默认 FEE_MAIN 0.1
  var shRate = (fc && fc.transfer_fee_rate_sh != null) ? fc.transfer_fee_rate_sh : 0.00001; // 过户费: 默认 FEE_MAIN 万0.1
  var sh = _gihIsShEtf(sel.etf_code) ? shRate : 0;
  var stamp = (fc && fc.stamp_duty_rate != null) ? fc.stamp_duty_rate : 0;     // 印花税: 默认 FEE_MAIN 恒0

  var buyPriceNew = closeBuy * (1 + s);
  if (buyPriceNew <= 0) return { pr: 0, rp: 0, hd: _gihDaySpan(sel && sel.buy_date, dt), flag: "buy_zero", sell_price: 0 };
  var sharesNew = amt / (buyPriceNew * (1 + c + sh));
  var grossNew = sharesNew * buyPriceNew;
  var commBuy = grossNew * c;
  if (commBuy < minC) {
    sharesNew = (amt - minC) / (buyPriceNew * (1 + sh));
    grossNew = sharesNew * buyPriceNew;
    commBuy = minC;
  }
  var sellPriceNew = px * (1 - s);
  var sellAmountNew = sharesNew * sellPriceNew;
  var commSell = Math.max(sellAmountNew * c, minC);
  var transferFeeSell = sellAmountNew * sh;
  var stampDuty = sellAmountNew * stamp;
  var netNew = sellAmountNew - commSell - transferFeeSell - stampDuty;
  var profitNew = netNew - amt;
  var returnPctNew = profitNew / amt * 100;
  var hdReal = Math.round(_gihDaySpan(sel.buy_date, dt));
  return { pr: Math.round(profitNew * 10000) / 10000, rp: Math.round(returnPctNew * 10000) / 10000, hd: hdReal, sell_price: sellPriceNew };
}

window._kkellyRealNavEnsure = _gihRealNavEnsure;
window._kkellyRealizeRealForce = _gihRealizeRealForce;

// =============================== 盘中增量回测档(独立盘中视图, 2026-09-08 intraday-backtest-rerun) ===============================
// 背景: 交易日 9:40 盘中补跑(scripts/kelly_intraday_rerun.sh -> signal_kelly_backtest.py --intraday-rerun)
// 用今日真实开盘价把上一交易日信号提前入账, 产物独立小文件 signal_kelly_trades_intraday.json
// (只含 T 日信号交易, 定价=信号日 accum_nav × 今日开盘/信号日真实 close, 不覆盖 72MB 主档)。
// 报告: docs/kelly/analysis/intraday-backtest-rerun-design-20260908.md §6 用户拍板——「独立盘中视图+标注盘中价;
// 17:50 后前端自动以全量版为准, 盘中视图降级为历史临时视图」。前端在凯利区(lab.js)与模拟回测弹窗(app.js)
// 各以独立当日视图展示; 本模块是两消费点唯一实现(§22 同源一致性 + §5.4⑦ 防第二份实现漂移)。
// 活动判定(纯前端, 无交易日接口): file.intraday.mode=='intraday' && next_open_date==今日YYYYMMDD
//   && 现在<17:50 → 标注盘中价的活跃视图; 同日 >=17:50 → 降级灰注「已由全量版接管」(历史临时视图);
//   换日(next_open_date!=今日) → 不渲染(全量版已接管, 不残留陈旧 banner)。
// 经 window._kellyIntradayRender(anchorEl) 注入: fetch(单例 promise, _labCustomCacheBust 破缓存) → 贴到 anchor 之后。
(function () {
  var _INTRA_URL = "./data/signal_kelly_trades_intraday.json";
  var _promise = null;
  // #90 任务③: 当前增量表过滤后行集(render 点击 etf 走势时传给 _openEtfTrendPinModal 的事件来源)
  var _lastUnique = [];
  function _pad(n) { return n < 10 ? "0" + n : "" + n; }
  function _todayS() { var d = new Date(); return "" + d.getFullYear() + _pad(d.getMonth() + 1) + _pad(d.getDate()); }
  function _hm() { var d = new Date(); return d.getHours() * 100 + d.getMinutes(); }
  function _fmtDate(s) {
    // 20260907 -> 9/7
    if (!s || String(s).length !== 8) return s;
    return String(parseInt(s.slice(4, 6), 10)) + "/" + String(parseInt(s.slice(6, 8), 10));
  }
  // #326(2026-10-29): 本文件这两处是裸 fetch(不复用 fetchJSON),备站 ./data/ 必 404 → 原逻辑静默 null。
  //   主站正常时行为逐位不变(第一腿成功即返回);失败才补 ssd 最后一级(同一 R2 key)。
  function _intraFetchJsonOrNull(u) {
    return fetch(u, { cache: "no-store" })
      .then(function (r) { if (!r.ok) return null; return r.json(); })
      .catch(function () { return null; });
  }
  function _intraFetchWithFallback(u) {
    return _intraFetchJsonOrNull(u).then(function (d) {
      if (d) return d;
      var ssd = (typeof window._tdsSsdUrlFor === "function") ? window._tdsSsdUrlFor(u) : null;
      return ssd ? _intraFetchJsonOrNull(ssd) : null;
    });
  }
  function _fetch() {
    if (_promise) return _promise;
    var cb = (typeof _labCustomCacheBust === "function" && _labCustomCacheBust()) || "";
    _promise = _intraFetchWithFallback(_INTRA_URL + (cb ? "?v=" + cb : ""));
    return _promise;
  }
  function _esc(x) {
    return String(x == null ? "" : x).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  // 2026-09-08 中文化(用户反馈): 信号英文→中文。labelKey 与 app.js _SIG_TYPE_META 同构,
  // 经 _t()(i18n.js 双字典) 求值 → 自动跟随精简关注版/完整买卖版切换(用户提示「轻量/完整版描述」)。
  // _t 定义于 i18n.js,本文件先加载,运行时(事件回调)必有 → typeof 防御兜底,缺失时回退原码。
  var _SIG_LABEL_KEYS = {
    buy: "type_buy", buy_aux: "buy_aux", buy_special: "buy_special", buy_backup: "buy_backup",
    band_hold: "band_hold", band_sell: "type_band_sell", sell: "sell_short", sell_stop_loss: "type_sell_stop_loss"
  };
  function _sigCName(sig) {
    var lk = _SIG_LABEL_KEYS[sig] || sig;
    return (typeof _t === "function") ? _t(lk) : lk;
  }
  // index_id→中文名: 复用 app.js indexIdToName(_INDEX_NAME_MAP 全站单源, 与凯利交易日弹窗/首页信号卡同口径 §22);
  // typeof 防御(app.js 后加载), 映射不到保留原码(app.js indexIdToName 已兜底)。
  function _idxName(id) {
    if (id == null || id === "") return "";
    return (typeof indexIdToName === "function") ? (indexIdToName(id) || id) : id;
  }
  // ─── 盘中增量联动过滤(2026-09-09 #53 用户确认: 切换模式顶部增量跟着变) ───
  // 渲染时按 opts 联动: ①opts.mode→只取该卖出模式象限(复刻 app.js _simBuildModePool 口径:
  //   baseKey 去重+缺失聚合维度按 qk 补全); ②opts.modeId+fadeOn→复用宿主过滤谓词
  //   window._simPassesFade/_simActiveMonthMask(s06/s06p1 走 per-date _tdsS06FiltersForDate,
  //   静态模式走 _tdsFadeModeById 键集构建 58 键布尔); ③opts.K→每日 top-K(排序口径与
  //   app.js _simRenderOnce 同源)。§5.4⑦: 全部复用宿主现成过滤链, 严禁另写过滤副本防漂移;
  //   opts 为空/缺字段 → 现状全量展示(单参数旧调用兼容)。
  var _simQkDimCompat = function (qk) {
    if (qk.indexOf("mkt_") === 0) return { type: "mkt", val: qk.slice(4) };
    if (qk.indexOf("etf_") === 0) return { type: "etf", val: qk.slice(4) };
    if (qk.indexOf("sig_") === 0) return { type: "sig", val: qk.slice(4) };
    if (qk.indexOf("rating_") === 0) return { type: "rating", val: qk.slice(7) };
    return null;
  };
  var _intradayBaseKey = function (t, fIdx) {
    return (t[fIdx.signal_date] || "") + "|" + (t[fIdx.index_id] || "") + "|" + (t[fIdx.signal] || "") + "|" + (t[fIdx.buy_date] || "") + "|" + (t[fIdx.etf_code] || "");
  };
  // 按 mode 建池(与 app.js _simBuildModePool 同构: baseKey 去重 + 缺失维度按 qk 补全)
  var _intradayPool = function (d, mode, fIdx) {
    var seen = {}, out = [];
    for (var qk in d.quadrants) {
      var dim = _simQkDimCompat(qk);
      var arr = (d.quadrants[qk] && d.quadrants[qk][mode]) || [];
      for (var i = 0; i < arr.length; i++) {
        var orig = arr[i];
        if (fIdx.signal_date == null || fIdx.index_id == null || fIdx.signal == null || fIdx.buy_date == null || fIdx.etf_code == null) { out.push(orig); continue; }
        var bk = _intradayBaseKey(orig, fIdx);
        var rec = seen[bk];
        if (!rec) {
          rec = orig.slice();
          rec._mktD = ""; rec._etfD = ""; rec._ratD = "";
          seen[bk] = rec;
          out.push(rec);
        }
        if (dim) {
          if (dim.type === "mkt") { if (!rec._mktD) rec._mktD = dim.val; }
          else if (dim.type === "etf") { if (!rec._etfD) rec._etfD = dim.val; }
          else if (dim.type === "rating") { if (!rec._ratD) rec._ratD = dim.val; }
        }
      }
    }
    return out;
  };
  var _intradayFiltersFor = function (modeId) {
    var preset = (typeof _tdsFadeModeById === "function") ? _tdsFadeModeById(modeId) : null;
    if (!preset) return null;
    if (preset.dynamic) return { dynamic: true };
    if (Array.isArray(preset.keys)) {
      var f = {};
      for (var i = 0; i < _KELLY_FADE_ALL_KEYS.length; i++) f[_KELLY_FADE_ALL_KEYS[i]] = false;
      for (var j = 0; j < preset.keys.length; j++) f[preset.keys[j]] = true;
      return { dynamic: false, filters: f };
    }
    return null;
  };
  // 降亏过滤单笔判定(精确复用宿主谓词, 非副本): 返回 {keep, note}
  var _intradayFadeKeep = function (t, fIdx, cfg) {
    var filters = null, dS = String(t[fIdx.signal_date] || "");
    if (cfg.dynamic) {
      filters = (typeof _tdsS06FiltersForDate === "function") ? _tdsS06FiltersForDate(dS) : null;
      if (!filters) return { keep: true, note: "failopen" };   // 快照缺行/不可用 → fail-open(与主档同语义)
    } else {
      filters = cfg.filters;
    }
    if (typeof window._simPassesFade !== "function" || typeof window._simActiveMonthMask !== "function") {
      return { keep: true, note: "nofn" };   // 宿主谓词缺失 → fail-open 并标注(不静默)
    }
    var keep = !!window._simPassesFade(t, fIdx, filters, window._simActiveMonthMask(filters));
    return { keep: keep, note: keep ? "kept" : "filtered" };
  };
  // 每日 top-K(排序口径与 app.js _simRenderOnce 同源: track_score DESC → rating → signal → buy_date ASC)
  var _intradayTopK = function (rows, fIdx, K, modeId) {
    if (!(K > 0)) return rows;
    // s06p1(2026-08-29 观察档): 与主档 _simRenderOnce 每日 top-K 前同源剔除——仅 K=1 时剔除 rating=high
    // (mid/low 递补), K=2/3/4 不剔(Δ=0 铁律)。单一事实源=本文件 _tdsS06P1StripHigh(modeId, K), 禁止写死副本。
    if (_tdsS06P1StripHigh(modeId, K)) {
      rows = rows.filter(function (t) { return String(t[fIdx.rating] || "") !== "high"; });
    }
    var byDate = {};
    rows.forEach(function (t) { var sd = String(t[fIdx.signal_date] || ""); (byDate[sd] || (byDate[sd] = [])).push(t); });
    var RATING_RANK = { high: 0, mid: 1, low: 2, _d: 3 };
    var SIG_RANK = { buy_backup: 0, buy: 1, buy_aux: 2, buy_special: 3, _d: 9 };
    var _rk = function (r) { return (Object.prototype.hasOwnProperty.call(RATING_RANK, r) ? RATING_RANK[r] : 3); };
    var _sk = function (s) { return (Object.prototype.hasOwnProperty.call(SIG_RANK, s) ? SIG_RANK[s] : 9); };
    var out = [];
    for (var sd in byDate) {
      var rows2 = byDate[sd];
      rows2.sort(function (a, b) {
        var sa = Number(a[fIdx.track_score]); var sb = Number(b[fIdx.track_score]);
        if (sb !== sa) return sb - sa;
        var ra = _rk(String(a[fIdx.rating] || "")), rb = _rk(String(b[fIdx.rating] || ""));
        if (ra !== rb) return ra - rb;
        var sga = _sk(String(a[fIdx.signal] || "")), sgb = _sk(String(b[fIdx.signal] || ""));
        if (sga !== sgb) return sga - sgb;
        var da = String(a[fIdx.buy_date] || ""), db = String(b[fIdx.buy_date] || "");
        return da < db ? -1 : (da > db ? 1 : 0);
      });
      for (var j = 0; j < Math.min(K, rows2.length); j++) out.push(rows2[j]);
    }
    return out;
  };
  function _bannerHtml(d, opts) {
    if (!d || !d.intraday || d.intraday.mode !== "intraday") return "";
    var meta = d.intraday;
    var sameDay = meta.next_open_date === _todayS();
    if (!sameDay) return "";               // 换日 → 不渲染(全量版已接管)
    var active = _hm() < 1750;             // 同日 17:50 前 → 活跃盘中视图
    var f = d.fields || [];
    function I(nm) { return f.indexOf(nm); }
    var si = I("signal_date"), xi = I("index_id"), gi = I("signal"), ci = I("etf_code"),
        ni = I("etf_name"), bi = I("buy_price"), pi = I("current_price"), rmi = I("return_pct"),
        srI = I("sell_reason"),
        // #90 方案C(2026-09-09): 真实市价列(盘中产物重跑后含, 老产物缺字段时 I() 返回 -1, 展示回退复权价)
        rbi = I("real_buy_price"), rpi = I("real_current_price");
    // 完整字段索引(供宿主谓词 _simPassesFade 使用, 与主档 fIdx 同构)
    var fIdx = {};
    for (var _fiI = 0; _fiI < f.length; _fiI++) fIdx[f[_fiI]] = _fiI;
    var optsMode = (opts && opts.mode) || null;
    var fadeOn = !(opts && opts.fadeOn === false);   // 缺省=开(与主档 fadeOn 缺省=开同语义)
    var modeId = (opts && opts.modeId) || null;
    var K = (opts && parseInt(opts.K, 10)) || 0;
    // 收集模式集 + 基笔池: 指定模式 → 单模式池(_simBuildModePool 口径, 带聚合维度);
    // 未指定 → 现状全 mode 并集去重(不重建池, 行=原数组引用, 行为与旧版逐位一致)
    var unique = [], modes = [], modeSeen = {};
    if (optsMode) {
      unique = _intradayPool(d, optsMode, fIdx);
      modes.push(optsMode);
    } else {
      var seen = {};
      for (var qk in d.quadrants) {
        var mk = d.quadrants[qk];
        for (var m2 in mk) {
          var arr = mk[m2];
          if (!modeSeen[m2]) { modeSeen[m2] = 1; modes.push(m2); }
          for (var i = 0; i < arr.length; i++) {
            var r = arr[i], key = String(r.join("|"));
            if (seen[key]) continue;
            seen[key] = 1;
            unique.push(r);
          }
        }
      }
    }
    modes.sort();
    var nAll = unique.length;
    if (nAll === 0) return "";
    // 联动过滤(复用宿主谓词)
    var linked = fadeOn && modeId;
    var cfg = linked ? _intradayFiltersFor(modeId) : null;
    var fNotes = [], nKept = nAll;
    if (cfg) {
      var kept = [];
      var failopenCnt = 0, nofnCnt = 0;
      for (var j2 = 0; j2 < unique.length; j2++) {
        var rr = _intradayFadeKeep(unique[j2], fIdx, cfg);
        if (rr.keep) { kept.push(unique[j2]); if (rr.note === "failopen") failopenCnt++; }
        else if (rr.note === "nofn") { kept.push(unique[j2]); nofnCnt++; }
      }
      if (failopenCnt > 0) fNotes.push("⚠ " + failopenCnt + " 笔快照缺行未过滤(fail-open)");
      if (nofnCnt > 0) fNotes.push("⚠ 过滤谓词缺失, 已全量展示");
      unique = kept;
    }
    if (K > 0) unique = _intradayTopK(unique, fIdx, K, modeId);
    _lastUnique = unique; // #90 任务③: 供 etf 点击走势取事件来源(过滤+K 后当前行集)
    nKept = unique.length;
    var cap = _fmtDate(meta.rerun_date || "");
    var R = active
      ? '#e74c3c'
      : '#999';
    // ─── 未定价标的(2026-10-12, #254 治本 / 冻结接口 intraday.unpriced_codes) ───
    // intraday.unpriced_codes = 本期内「未计入买价基准」的全部标的代码(根级, 无 meta 层);
    // intraday.unpriced_zero_volume_codes = 其中「09:40 前零成交」类的子集(后端补丁字段, 可缺失)。
    // 文案分两档(主控裁决 M1): 甲档 = zero_volume 覆盖 unpriced 全部成员(全属零成交类)→ 保留
    //   「零成交 / 非数据故障」断言; 乙档 = 否则(含「取不到价/源挂」类, 或 zero_volume 缺失/为空)
    //   → 中性措辞(不武断说是零成交)。
    // 优雅降级: unpriced_codes 缺失/非数组/空 → 完全不显示该行(不报错、零 pageerror)。
    // 计数=批次级(不随模式/降亏/K 过滤变化), 两消费点(lab 交易记录弹窗 / app 首页模拟弹窗)同源一致(§22)。
    var unpriced = (meta && Array.isArray(meta.unpriced_codes))
      ? meta.unpriced_codes.filter(function (c) { return c != null && c !== ""; })
      : [];
    var nUnpriced = unpriced.length;
    var zv = (meta && Array.isArray(meta.unpriced_zero_volume_codes))
      ? meta.unpriced_zero_volume_codes.filter(function (c) { return c != null && c !== ""; })
      : [];
    var zvSet = {};
    for (var _zvi = 0; _zvi < zv.length; _zvi++) zvSet[zv[_zvi]] = 1;
    // 甲档判据: unpriced 非空 且 每个成员都落在 zero_volume 集里(zv 非空保证; 集合层面 zv ⊇ unpriced)。
    var allZeroVol = nUnpriced > 0 && zv.length > 0 && unpriced.every(function (c) {
      return Object.prototype.hasOwnProperty.call(zvSet, c);
    });
    // ≤8 只时列代码(超 8 只不列, 控行宽); README/公示已标注此规则。
    var _codesTxt = (nUnpriced <= 8) ? '(' + _esc(unpriced.join('、')) + ')' : '';
    // 说明行: 甲档带「零成交/非数据故障」断言, 乙档中性不断言成因; 仅非空时渲染。
    var unpricedTxt = nUnpriced > 0
      ? '<div class="kelly-intraday-unpriced">ℹ️ 本期 <b>' + nUnpriced + '</b> 只标的 '
        + (allZeroVol
          ? '09:40 前无成交(未定价),未计入买价基准' + _codesTxt + '。此为开盘初段零成交的已知正常形态, 非数据故障; 其余标的不受影响。'
          : '未取得可证实为今日的开盘价(未定价),未计入买价基准' + _codesTxt + '。其余标的不受影响。')
        + '</div>'
      : '';
    // 买价基准宣称(2026-10-12): 有未定价标的后「买价=今日真实开盘价」不再无条件成立 → 带条件表述
    // (两档同源中立, 不断言成因); 无未定价标的时逐字维持原宣称(零回归)。
    var basisCaveat = nUnpriced > 0
      ? '；<b>' + nUnpriced + ' 只未定价</b>标的未计入买价基准(见本行下方说明)'
      : '';
    // 脚注条件短语(两档区分: 甲档零成交 / 乙档中性)。
    var footCaveat = nUnpriced > 0
      ? '；本期有 ' + nUnpriced + ' 只标的' + (allZeroVol ? ' 09:40 前无成交,' : '未取得可证实为今日的开盘价,') + ' 未计入买价基准(未定价)'
      : '';
    // 口径标注: 联动态显示(模式/降亏/K 过滤后 N 笔), 现状态显示 N 笔(全部卖出模式);
    // fadeOn=false 时降亏未生效(不显示 modeId), 但 K 独立生效照常标注。
    var scopeTxt;
    if (optsMode) {
      var _bits = ['按 <b>' + _esc(optsMode) + '</b> 卖出模式'];
      if (linked && modeId) _bits.push('<b>' + _esc(modeId) + '</b>降亏');
      if (K > 0) _bits.push('K=' + K);
      scopeTxt = _bits.join(' · ') + ' 过滤后 <b>' + nKept + '</b>/' + nAll + ' 笔' + (fNotes.length ? '（' + fNotes.join('；') + '）' : '');
    } else {
      scopeTxt = '提前入账 <b>' + nAll + '</b> 笔（' + modes.length + ' 卖出模式）';
    }
    var head = active
      ? '<b>📊 盘中增量回测</b> · 上一交易日(<b>' + cap + '</b>)信号已用今日开盘价<br>' + scopeTxt + ' · <b style="color:' + R + '">标注=盘中价（买价=今日真实开盘定价' + basisCaveat + '，当前价/收益率盘中实时跟随，非最终收盘口径）</b>'
      : '<b>📋 盘中增量回测</b> · <span style="color:' + R + '">已由 17:50 全量版接管（本视图为盘中历史临时视图，价格仍为盘中口径，最终以全量版为准）</span>';
    var rows = "";
    for (var j = 0; j < unique.length; j++) {
      var row = unique[j];
      // #90 方案C(2026-09-09): 买价/当前价展示真实市价(real_ 字段优先, 老产物缺字段回退复权 buy_price/current_price, 不白屏)
      var bpx = (rbi >= 0 && row[rbi] != null && row[rbi] !== "" && +row[rbi] > 0) ? row[rbi] : row[bi];
      var cur = (rpi >= 0 && row[rpi] != null && row[rpi] !== "" && +row[rpi] > 0) ? row[rpi] : row[pi];
      var rp = row[rmi];
      var bpxTxt = bpx == null || bpx === "" ? "-" : (typeof bpx === "number" ? bpx.toFixed(4) : bpx);
      var curTxt = cur == null || cur === "" ? (row[srI] == null ? "持仓中" : "-") : (typeof cur === "number" ? cur.toFixed(4) : cur);
      var rpTxt = rp == null || rp === "" ? "" : (typeof rp === "number" ? (rp >= 0 ? "+" : "") + rp.toFixed(2) + "%" : rp);
      // 2026-09-08 中文化: 指数列走 _idxName(全站 indexIdToName), 信号列走 _sigCName(_t 双字典)
      // #90 任务③(2026-09-09): 盘中增量表 etf 代码列带 data-code/data-name + 点击走势类(与主交易记录表同交互),
      //   点击绑定在 render 内(el 插入 DOM 后), 复用 lab.js _openEtfTrendPinModal(全局函数, app.min.js 已加载)。
      rows += '<tr><td class="txt">' + _fmtDate(row[si]) + '</td><td class="txt">' + _esc(_idxName(row[xi])) + '</td><td class="txt">' + _esc(_sigCName(row[gi])) + '</td>' +
        '<td class="txt kelly-intraday-etf" data-code="' + _esc(row[ci]) + '" data-name="' + _esc(row[ni] || row[ci]) + '" title="点击查看走势"><span class="kelly-intraday-etf-code-link">' + _esc(row[ci]) + '</span>' + (row[ni] ? ' <span class="sim-etf-name-sub">' + _esc(row[ni]) + '</span>' : '') + '</td>' +
        '<td>' + bpxTxt + '</td><td>' + curTxt + '</td><td>' + rpTxt + '</td></tr>';
    }
    // 视觉整合(2026-09-08 用户反馈「与下方主交易记录表割裂」): 外层复用 .sim-table-wrap(与主表同容器),
    // 内层表用 .sim-intraday-tbl(与主表 .sim-tbl 同表头/行高/边框/字号体系, 见 style.css)。
    // 幂等容器 id 供 render 去旧插新(弹窗重开/筛选重渲染不累积)。
    // #90 收尾(2026-09-09) + 2026-09-10 P0 修复: 盘中表要"完全展开无内部纵向滚动条"(用户拍板, 与
    // 首页模拟回测·全历史真实过滤弹窗一致)。滚动条根因两件: ①.sim-table-wrap 全局 overflow-x:auto
    // 使同元素 overflow-y:visible 被 CSS 规范计算成 auto(内联 max-height:none+overflow-y:visible 无效,
    // 9/9 收尾已试); ②flex 父容器(.rule-modal-body max-height:85vh)把本容器 flex-shrink 压到不足内容高。
    // 根治: 移走内联 hack, 由 style.css 专用类 .kelly-intraday-view 统一覆盖——max-height:none +
    // flex-shrink:0 → 容器高度=内容高(60+ 行也不出内部滚动条), overflow-x:auto 保留窄屏横滚,
    // overflow-y 自然不滚(高度即内容, 无溢出)。窄屏横滚仍在容器内发生, 不撑破弹窗(M5 模式)。
    return '<div class="sim-table-wrap kelly-intraday-view" id="kelly-intraday-view">' +
      '<div class="kelly-intraday-note' + (active ? ' kelly-intraday-note-active' : ' kelly-intraday-note-idle') + '">' + head + unpricedTxt + '</div>' +
      '<table class="sim-intraday-tbl"><thead><tr>' +
      '<th class="txt">信号日</th><th class="txt" title="指数(信号标的)">指数</th>' +
      '<th class="txt">信号</th><th class="txt">入账ETF</th>' +
      '<th title="盘中价=信号日净值×今日真实开盘/信号日收盘' + (nUnpriced > 0 ? '（' + nUnpriced + ' 只未定价标的未计入买价基准）' : '') + '">买入价(盘中)</th>' +
      '<th title="盘中实时市价(约10分钟跟随刷新), 持仓中未卖出">当前价(盘中)</th>' +
      '<th>收益率</th></tr></thead><tbody>' + rows + '</tbody></table>' +
      '<div class="kelly-intraday-foot">' +
      (active ? '⏰ 当前价/收益率盘中约10分钟跟随行情刷新；17:50 全量回测后前端自动以全量版为准, 本盘中视图降级为历史临时视图（价格可能随收盘口径跳变）。' : '') +
      '定价口径与主档一致（信号次日开盘）, 仅价格源=今日真实开盘(akshare)' + footCaveat + '。纯展示, 不构成投资建议。</div></div>';
  }
  // #90 任务③(2026-09-09): 盘中增量表 etf 代码点击 → 走势+买卖/强平 pin 弹窗。
  // 复用 lab.js _openEtfTrendPinModal(全局 async 函数), 事件源=当前过滤后行集 _lastUnique + 盘中产物 fields;
  // eliminated=[](盘中增量无淘汰区)。srcRow 传触发行(关闭后高亮定位)。
  // 2026-09-10 修复(用户反馈点击无弹窗): 改为容器级 click 委托。根因=lab.min.js 是懒加载(index.html
  // 不再预加载, 切 lab tab 才注入 app.js loadLabScript()), 首页弹窗盘中表渲染时 _openEtfTrendPinModal
  // 常未定义 → 旧实现 _bindEtfClicks 开头 typeof 防御直接 return → td.onclick 永不绑定 → 点击无反应
  // (与主交易记录表不一致)。委托方案天然免疫加载时序: 事件发生时(用户点击)才实时取参调用。
  // 叠加自动懒加载: lab.min.js 未注入时先走 loadLabScript()(app.js 全局, single promise)加载完成后立即弹,
  // 任何展示位/任何时序点击都能弹; loadLabScript 也不可用(异常环境)才静默。幂等: render 每次新建容器
  // 元素, 元素级标记防同一元素重复绑双保险。
  function _bindEtfClicks(rootEl, d) {
    if (!rootEl || rootEl.__kellyIntradayEtfDelegated) return;
    rootEl.__kellyIntradayEtfDelegated = true;
    var _openPin = function (td) {
      var code = td.getAttribute("data-code") || "";
      var nm = td.getAttribute("data-name") || "";
      window._openEtfTrendPinModal(code, nm, _lastUnique, [], (d && d.fields) || [], td.closest ? td.closest("tr") : null, null);
    };
    rootEl.addEventListener("click", function (ev) {
      var td = ev.target && ev.target.closest ? ev.target.closest(".kelly-intraday-etf") : null;
      if (!td || !td.getAttribute) return;
      if (!td.getAttribute("data-code")) return;
      if (typeof window._openEtfTrendPinModal === "function") {
        ev.preventDefault();
        ev.stopPropagation();
        _openPin(td);
        return;
      }
      var loader = window.loadLabScript;
      if (typeof loader !== "function") return;  // 异常环境(无 loader) → 静默无害
      ev.preventDefault();
      ev.stopPropagation();
      loader().then(function () {
        if (typeof window._openEtfTrendPinModal !== "function") return;
        _openPin(td);
      }).catch(function () { /* 懒加载失败 → 静默 */ });
    });
  }
  // ─── 盘中轮询刷新(2026-09-10 用户拍板: 当前价跟随盘中实时行情) ───
  // 后端 realtime/close pipeline 每 10 分钟刷新盘中档 real_current_price/return_pct 并上传 R2;
  // 前端盘中活跃时段(_hm()<1750 && next_open_date==今日) 每 60s 重拉重渲染, 显示价格跳变。
  // 清理: interval 句柄按弹窗容器(anchorEl)属性挂, 每次 render 先清同 anchor 旧轮询(幂等单例);
  //   宿主弹窗隐藏(display:none, FAIL1 修)/anchor 离开 DOM(isConnected=false)/换日/17:50 后 →
  //   下个 tick 判 false 自动停(防泄漏); 弹窗重开 → render 重挂恢复。
  // FAIL1 修(2026-09-10 reviewer): 弹窗关闭(lab.js overlay display:none / app.js .hidden)只是隐藏元素,
  // anchorEl 仍在 DOM(isConnected=true) → 旧实现 _pollActive 判 true, interval 每 60s 照常 fetch+重渲染。
  // 宿主可见性感知: 沿祖先链查 getComputedStyle display/visibility, 任一隐藏 → 判隐藏。
  // 选 getComputedStyle 祖先链而非 offsetParent(offsetParent 对 position:fixed 恒 null, 会误杀可见弹窗)。
  // 弹窗隐藏 → tick 判 false → _stopPoll 清句柄(单例不泄漏); 弹窗重开 → render 走 _ensurePoll 重挂
  // (每次 render 先 _stopPoll 幂等清同 anchor 旧轮询, 再重挂, 无多实例累积)。
  function _hostHidden(anchorEl) {
    var el = anchorEl;
    while (el && el.nodeType === 1 && el !== document.body && el !== document.documentElement) {
      var st = getComputedStyle(el);
      if (st.display === "none" || st.visibility === "hidden") return true;
      el = el.parentNode;
    }
    return false;
  }
  // 首拉仍走 _fetch(单例 promise 幂等), 轮询走 _fetchFresh(破单例缓存, 重拉即拿新数据)。
  function _pollActive(anchorEl, d) {
    if (!anchorEl || !anchorEl.isConnected) return false;      // 容器不在 DOM → 停
    if (_hostHidden(anchorEl)) return false;                   // FAIL1: 宿主弹窗隐藏(display:none) → 停轮询
    if (!d || !d.intraday || d.intraday.mode !== "intraday") return false;
    if (d.intraday.next_open_date !== _todayS()) return false; // 换日 → 停(全量版已接管)
    if (_hm() >= 1750) return false;                            // 17:50 后 → 停(视图降级)
    return true;
  }
  function _stopPoll(anchorEl) {
    if (anchorEl && anchorEl.__kellyIntradayIv) {
      clearInterval(anchorEl.__kellyIntradayIv);
      anchorEl.__kellyIntradayIv = null;
    }
  }
  function _fetchFresh() {
    var cb = (typeof _labCustomCacheBust === "function" && _labCustomCacheBust()) || "";
    return _intraFetchWithFallback(_INTRA_URL + (cb ? "?v=" + cb : ""));
  }
  function _ensurePoll(anchorEl, opts, d) {
    if (!_pollActive(anchorEl, d)) { _stopPoll(anchorEl); return; }
    if (anchorEl.__kellyIntradayIv) return;   // 同容器已有轮询, 不重复挂
    anchorEl.__kellyIntradayIv = setInterval(function () {
      // 先判再拉(FAIL1 强化): 隐藏/换日/17:50 在 fetch 前拦截, 不发无谓请求。
      // 判据用 render 时初始 d(隐藏/换日/17:50 与 d 内容无关, 等价且省一次白拉)。
      if (!_pollActive(anchorEl, d)) { _stopPoll(anchorEl); return; }
      _fetchFresh().then(function (nd) {
        if (!_pollActive(anchorEl, nd)) { _stopPoll(anchorEl); return; }
        _renderInner(anchorEl, opts, nd);
      });
    }, 60000);
  }
  function _renderInner(anchorEl, opts, d) {
    // 联动过滤前置预热(与主档同语义): ①降亏特征 JSON(app.js _simEnsureLossFeat, 新键判定查值);
    // ②s06 快照(_tdsS06StateEnsure, per-date 基座查值)。均失败/缺失 → 过滤 fail-open, 不静默。
    var pre = Promise.resolve();
    if (opts && opts.modeId && opts.fadeOn !== false) {
      if (typeof window._simEnsureLossFeat === "function") {
        pre = pre.then(function () { return window._simEnsureLossFeat().catch(function () { return null; }); });
      }
      if (typeof window._tdsS06StateEnsure === "function") {
        pre = pre.then(function () { return window._tdsS06StateEnsure().catch(function () { return null; }); });
      }
    }
    return pre.then(function () {
      var html = _bannerHtml(d, opts);
      // 幂等(2026-09-08 收进 lab 交易记录弹窗后弹窗重渲染/筛选翻页会重复调 render): 先移除 anchor 后旧容器再插,
      // 保证任意消费点(首页弹窗/凯利交易弹窗)多次调用都只有一个增量视图(§22 单源不漂移)。
      var prev = anchorEl.nextElementSibling;
      if (prev && prev.id === "kelly-intraday-view") {
        anchorEl.parentNode.removeChild(prev);
      }
      if (!html) return;
      var el = document.createElement("div");
      el.innerHTML = html;
      var rootEl = el.firstElementChild;
      anchorEl.insertAdjacentElement("afterend", rootEl);
      _bindEtfClicks(rootEl, d);
    });
  }
  function render(anchorEl, opts) {
    if (!anchorEl || !anchorEl.parentNode) return;
    _stopPoll(anchorEl);   // 幂等: 每次 render 先清同 anchor 旧轮询, 防多弹窗/筛选联动累积
    _fetch().then(function (d) {
      _renderInner(anchorEl, opts, d);
      _ensurePoll(anchorEl, opts, d);
    });
  }
  window._kellyIntradayRender = render;
  window._kellyIntradayFetch = _fetch;
})();

window._kkellyRealNavEnsure = _gihRealNavEnsure;
window._kkellyRealizeRealForce = _gihRealizeRealForce;

// === 移动端说明折叠公共 helper(2026-09-19, §6 mobile-progressive-disclosure) ===
// 用途: 后续 tab 接入移动端「说明/引导/免责默认收起 + localStorage 记忆」的统一入口, 避免逐页自造。
// 用法: collapseOnMobile('.risk-banner', 'tds_collapse_risk') — 在对应 tab render 后调用一次。
// 行为: 匹配元素须为 <details>/<summary> 结构。
//   移动端(≤760px): 一律默认收起(数据优先, 展开需用户点一下)。
//   桌面端(>760px): 默认展开(零回归); 用户曾主动收起则尊重其选择(存 storageKey)。
//   toggle 事件写回 storageKey(open/closed), 与 lab 页新手引导持久化同模式。
// 本批次仅定义未调用(其他 tab 后续接入), sigkelly 已用 lab.js 内联逻辑实现(见 §1-§4)。
window.collapseOnMobile = function (selector, storageKey) {
  try {
    var els = document.querySelectorAll(selector);
    for (var i = 0; i < els.length; i++) {
      (function (el) {
        if (!el || el.tagName !== "DETAILS") return;
        var saved = null;
        try { saved = localStorage.getItem(storageKey); } catch (e) {}
        var isMobile = window.matchMedia("(max-width:760px)").matches;
        if (isMobile) {
          el.removeAttribute("open");
        } else if (saved !== "closed") {
          el.setAttribute("open", "");
        }
        el.addEventListener("toggle", function () {
          try { localStorage.setItem(storageKey, el.open ? "open" : "closed"); } catch (e) {}
        });
      })(els[i]);
    }
  } catch (e) { /* 兜底不崩 */ }
};
