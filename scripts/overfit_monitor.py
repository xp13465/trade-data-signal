#!/usr/bin/env python3
"""过拟合监控系统 - 每日多维打点 + 4 维过拟合指标 + 综合风险分 + 预警通知。

目的
----
用户按 AFG 交易模式实操, 实操数据是硬检验。本脚本每日打点「准确率(回测口径 + 实盘口径)」历史序列,
自研 4 维度过拟合指标(回测-实盘偏离 / 滚动样本外 / 参数稳定 / 象限退化), 合成 0-100 综合风险分,
命中预警规则时通过 notify.py 发邮件 + Telegram + 飞书。

方法口径(与现有 v1.0.0 展示口径对齐)
------------------------------------
- 回测口径准确率: signal_kelly_trades.json 每笔交易按 signal_date 分组, return_pct>0 = 对(按模式卖出到期收益方向)。
- 实盘口径准确率: signal_daily 每信号日 -> signal_daily 日收盘对应的 index_daily 收盘, 看多(buy/buy_aux/buy_special/buy_backup)
  信号日收盘->最新收盘上涨 = 对; band_hold 中性不计。
  2026-08-17 用户拍板方案A「实盘限定回测宇宙」: 实盘线只统计回测宇宙内信号(信号类型 ∈ 买入白名单
  buy/buy_aux/buy_special/buy_backup + board_etf_map 有非空 track_score 即 _bt_in_universe=True, 与 §23.6
  universe_rules.yaml 单一事实源对齐), 卖/止损卖/情绪类/全球商品利率/港股行业/未入样 buy 类等回测不测的信号
  全部剔除, 使实盘线与回测线比同一批买入信号(此前把卖类/情绪类 ~22% 命中率信号混入实盘总样本, 造成口径错位)。
- 4 维过拟合风险分(0-100): risk_score = 0.40*D1(回测-实盘偏离) + 0.25*D2(滚动样本外衰减) + 0.20*D3(参数稳定) + 0.15*D4(象限退化)。
  等级: 绿 <30(正常) / 黄 30-60(关注) / 红 >60(高风险)。
- 各维度按滚动窗口 w30/w60/w90 加权偏重最新(30 灵敏 / 90 稳健)。
- 样本数下限(2026-08-17 用户拍板「样本数不要做限制」): 完全去掉样本充足阈值判定, 各统计口径(10/15/30/60/100)
  有多少样本画多少, 早期窗口不满 / 稀疏维度的档位照常算 win_rate(n 值照常输出, 前端看 n 判断可信度)。
  落地于 rolling_win_rates, 前端 _overfitSampleInsufficient 同步删除。

输入依赖
--------
- DB: ${REPO}/data/sentiment.db(signal_daily 信号权威历史 / index_daily 指数收盘价)
- JSON: static-site/data/signal_kelly_trades.json(回测成交明细, 2011-2026, 16 象限 x 10 模式)
- YAML: config/indicators.yaml(index_id -> market 大类映射, 与 signal_kelly_backtest.py 同源)
- 运行时必须在 trade-data/ 下跑(REPO=trade-data 主库, cwd 语义同 signal_kelly_backtest.py)

输出
----
${REPO}/static-site/data/overfit_monitor.json(随 export/deploy 三步同步 R2 + 备站, 见 doc §4.1)

关键参数种子
-----------
DEFAULT_K=1 / AFG_MODES=["A","F","G"] / OVERFIT_MODE="G"(默认预警/主展示口径)
WINDOWS=[30,60,90] / D1 权重=0.40 / D2=0.25 / D3=0.20 / D4=0.15
偏离阈值: >+10% 低 / 0~10% 正常 / -10%~0 关注 / <-10% 高风险
OOS 阈值: 样本外衰减(调参窗口胜率-检验窗口胜率)/调参窗口胜率 >20% 高 / 10-20% 关注 / <10% 正常
          (告警 oos_fail 在衰减 >10% 即 d2>=60 触发, 文案须与之一致)
参数敏感: 微扰收益变化 >30% 或符号翻转 -> 尖峰; 10-30% 关注; <10% 稳定
象限退化: 连续 N 日实盘胜率 < 回测预期-10pp 或跌破 50%

复现命令
--------
cd /Users/linhuichen/code/trade-data
.venv/bin/python scripts/overfit_monitor.py            # 每日增量打点(21:40 launchd)
.venv/bin/python scripts/overfit_monitor.py --rebuild  # 全量历史回算(一次性, 建曲线)
.venv/bin/python scripts/overfit_monitor.py --dry-run  # 不打点只评估预警 + 试发(测试)

数据截止: signal_daily MAX(date)=20260814; trades 2011-01-19 -> 2026-08-13
"""
import argparse
import bisect
import json
import math
import os
os.environ.setdefault("NOTIFY_SOURCE", os.path.basename(__file__))  # #245 批2 W1: 台账 source 溯源
import re
import sqlite3
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime, date as date_cls, timedelta

import yaml

# ── 路径 ──────────────────────────────────────────────────────────────────────
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))   # trade-data/scripts/
sys.path.insert(0, SCRIPT_DIR)
# 统一部署源树/上传 helper(防再犯机制 E, 2026-08-18): REPO = 部署源树(trade-data),
# guard_deploy_source_tree 防误写 git 仓(trade); R2 上传 env 用 force_env 强制覆盖。
# ⚠ 惰性求值(方案 A, 2026-09-30 用户拍板): 守卫绝不能在模块顶层调用——pick_repo() 无 env 时
# 按各树 static-site/data/overview.json 的 date 最新挑树, 本机主仓 trade 的 overview(20260924)
# 反而比 trade-data(20260917)新 → 必选 git 仓 → import 一进模块就 guard_deploy_source_tree 触发
# SystemExit + 假告警(2026-09-30 14:07 真实误报)。故顶层只做 pick_repo()(纯解析, 读 overview
# date, 零阻断零告警), 守卫调用移到 build_output(真正写/上传路径)开头, 写路径保护不弱化。
from pick_repo import pick_repo, pick_git_repo, force_env, guard_deploy_source_tree  # noqa: E402
# trade 行 schema 单一事实源(防列序漂移, 2026-08-23/09-15 两次同款病灶): 不再各自硬编码 FIELD。
# signal_kelly_backtest 顶层仅常量/函数定义, 无 DB 连接/重计算副作用, import 安全。
from signal_kelly_backtest import TRADE_FIELDS  # noqa: E402
from util_atomic import atomic_write_json  # noqa: E402  (原子写公共模块, 2026-09-22 非 kelly 链路统一)
from notify_sent import notify_state  # noqa: E402  #241 同族: 通知结果三态判据唯一实现, 不看 rc
REPO = str(pick_repo())         # trade-data/(部署源树); 惰性求值: guard 见 build_output 开头

# ── 常量 ──────────────────────────────────────────────────────────────────────
BUY_SIGNALS = ("buy", "buy_aux", "buy_special", "buy_backup")
SELL_SIGNALS = ("sell", "sell_stop_loss")
_BUY_SIG_SET = set(BUY_SIGNALS)
# top-K 排序常量(与首页 _posCapSortedFn / lab 同源, §23.6): rating 高>中>低>空; signal 备买>主买>辅买>追买
_TOPK_RC = {"high": 0, "mid": 1, "low": 2, "": 3}
_TOPK_SC = {"buy_backup": 0, "buy": 1, "buy_aux": 2, "buy_special": 3}
AFG_MODES = ["A", "F", "G"]
# 统计口径可选项(交易日): 10/15/30/60/100, 默认 60(2026-08-16 用户定: 显示可选口径, 两图随口径重算)
WINDOWS = [10, 15, 30, 60, 100]
DEFAULT_K = 1
OVERFIT_MODE = "G"        # 主展示/预警口径的卖出模式(用户主推 G = 信号驱动卖出)
SURFACE_DAYS = 200        # 曲线序列裁剪窗口(2026-08-16: 前端显示范围上限 180, 序列只需 ~200 天即够画; 体积控制)
# 告警去重窗口: 23 小时(82800s), **不用 24h(86400s)**。
# 依据(2026-11-11 RCA /tmp/notify-rca-20261111.md): 本任务每日 21:40 定时启动, 通知环节恒在
# 开跑后 ~55-75s 才走到 notify.py(check_dedup), 上一轮 last_alerted 落在 21:40:54~21:41:15
# (台账实测), 于是每轮 age≈86388s、只差 12s 不满 86400s ⇒ 被 dedup 抑制; 而抑制不落窗
# (update_dedup 仅发送成功后写) ⇒ 下一轮 age≈48h 才放行 = **隔天一发**。
# 23h 给「定时抖动 + 计算耗时」留 1h 余量, 保证每个交易日都能真发出, 同时仍拦截同日重跑轰炸。
NOTIFY_DEDUP_WINDOW_SECS = 82800
# 4 维权重
W_D1, W_D2, W_D3, W_D4 = 0.40, 0.25, 0.20, 0.15

OUT_JSON = os.path.join(REPO, "static-site", "data", "overfit_monitor.json")
# B拆分(2026-08-24 提速组合A+B+C+D): K档扩展 bank(by_k/filtered_by_k)单独落 ext 文件。
# 主文件只留默认首屏渲染所需(accuracy/overfit 核心曲线 + filtered 默认bank + recent 组集明细),
# by_k/filtered_by_k 占原文件 77% 体积(compact 口径 2.5MB/9.7MB)且仅「K档×{p8对照/组集失败/降亏关}」
# 组合消费(app.js _ovBank), 前端按需拉取(_fetchOverfitExt 单例 promise)。拆分前后数值逐位一致由
# scripts/check_overfit_split_parity.py 断言(§23.5 报告可复现)。
OUT_EXT_JSON = os.path.join(REPO, "static-site", "data", "overfit_monitor_ext.json")

# market -> 大类象限(与 signal_kelly_backtest.py 同源)
MARKET_QUAD_MAP = {
    "a": "mkt_a", "hk": "mkt_hk", "hk_industry": "mkt_hk",
    "global": "mkt_global", "industry": "mkt_industry", "concept": "mkt_concept",
}


# ── DB 连接 ──────────────────────────────────────────────────────────────────
def find_db():
    """sentiment.db 权威主库。cwd 必须在 trade-data/ 才读最新(trade/ 读滞后镜像)。"""
    candidates = [
        os.path.join(REPO, "data", "sentiment.db"),
        os.path.join(REPO, "data", "signal.db"),
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    raise FileNotFoundError("sentiment.db 未找到 (trade-data/data/)")


# ── 数据加载 ──────────────────────────────────────────────────────────────────
def load_market_map():
    """config/indicators.yaml -> {index_id: market}。"""
    p = os.path.join(REPO, "config", "indicators.yaml")
    if not os.path.exists(p):
        return {}
    with open(p, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    return {
        it.get("id"): it.get("market")
        for it in (cfg or {}).get("indices", []) if it.get("id") and it.get("market")
    }


# ── AI 宏降亏删线层判定(v1.1.0, 监控卡自动联动) ─────────────────────────────────
# 与 app/queries.py _ai_macro_hit_filters(L606-678, 8 键成员级) + _bt_in_universe(§23.6)
# 同源(v1.1.0 基准)。监控卡「AI降亏过滤」开关开启时，打点侧过滤掉被删线命中的信号，
# 让监控数据同步反映过滤后的实际(§23.3/§22 举一反三: 首页/凯利区已各自实现了该过滤层)。
# 判定为纯函数(无 DB 依赖, 便于单测)。返回 True = 该信号**被过滤**(命中 8 键 或 未入样本)。

def _ai_weekday(date_str):
    """信号日星期 0=Mon..6=Sun(与 queries._ai_macro_weekday 同款)；失败返 -1。"""
    if not date_str or len(date_str) < 8:
        return -1
    try:
        return datetime(int(date_str[0:4]), int(date_str[4:6]), int(date_str[6:8])).weekday()
    except ValueError:
        return -1


def _ai_quarter(mm):
    """信号月 -> 季度(ceil(mm/3))。"""
    if not mm or not mm.isdigit():
        return 0
    return (int(mm) + 2) // 3


# AI 宏 8 键成员(与 queries._AI_MACRO_BUY_SIGNALS 同源; 非买不判降亏, §23.6 MED3)
_AI_MACRO_BUY_SIGNALS = ("buy", "buy_aux", "buy_special", "buy_special_filtered", "buy_backup")
# 仅 A 股类(大盘择时只对 A 股类, 与 queries._AI_MACRO_A_STOCK_MARKETS 同源)
_AI_MACRO_A_STOCK_MARKETS = {"mkt_a", "mkt_concept", "mkt_industry"}


def ai_macro_hit_keys(date_str, signal, mkt, rating, ts):
    """返回命中 AI 宏 8 键中的 7 键(降亏条件名列表, 不含 excludeSpecialBear, 由 signal_ai_filtered 补)。
    入参: mkt=mkt_a/mkt_hk/..., rating=high/mid/low/''，ts=track_score|None。
    与 queries._ai_macro_hit_filters 同源(v1.1.0)。
    """
    _f = []
    _mm = date_str[4:6] if len(date_str) >= 8 else ""
    try:
        _dd = int(date_str[6:8])
    except (ValueError, IndexError):
        _dd = 0
    _wd = _ai_weekday(date_str) if date_str else -1
    _q = _ai_quarter(_mm)
    _sig = signal or ""
    if _sig not in _AI_MACRO_BUY_SIGNALS:
        return _f
    # 1 n2
    if _sig == "buy_special" and _mm == "11" and mkt == "mkt_industry":
        _f.append("n2NovSpecialIndustry")
    # 2 excludeSpecialBear (is_bull 在调用处算好, 传入 ts... 需再传 bull)
    # 2b k2c5HkChase
    if _sig in ("buy_special", "buy_backup") and mkt == "mkt_hk":
        _f.append("k2c5HkChase")
    # 3 janMidRating
    if _mm == "01" and 11 <= _dd <= 20 and rating == "mid":
        _f.append("janMidRating")
    # 4 janMidSpecial
    if _sig == "buy_special" and _mm == "01" and 11 <= _dd <= 20:
        _f.append("janMidSpecial")
    # 5 r7MayReinforced
    if ((mkt == "mkt_a" and _mm == "05") or (rating == "mid" and _mm == "05")
            or (_sig == "buy_special" and _mm == "11" and mkt == "mkt_industry")
            or (_sig == "buy_special" and _mm == "11" and _wd == 0)):
        _f.append("r7MayReinforced")
    # 6 excludeAuxCross
    if _sig == "buy_aux" and (_mm == "03" or _mm == "05"):
        _f.append("excludeAuxCross")
    # 7 greedy15(信号级可判定子集)
    if ((_sig == "buy_special" and _mm == "05")
            or (_sig == "buy_special" and _mm == "11" and mkt == "mkt_concept")
            or (_sig == "buy_special" and _mm == "03")
            or (_sig == "buy_aux" and _mm == "01")
            or (_sig == "buy" and _mm == "01")
            or (_mm == "03" and _wd == 2 and mkt == "mkt_concept" and rating == "low")
            or (_sig == "buy_aux" and _mm == "12" and ts is not None and ts < 50)
            or (_sig == "buy_aux" and _mm == "05")
            or (_sig == "buy_special" and _mm == "11" and mkt == "mkt_industry")
            or (_mm == "04" and _wd == 1 and mkt == "mkt_concept" and ts is not None and ts < 50)
            or (mkt == "mkt_global" and _q == 1 and _sig == "buy_aux" and rating == "low")
            or (_sig == "buy_special" and _mm == "09" and _wd == 2)):
        _f.append("greedy15")
    return _f


def signal_ai_filtered(date_str, signal, mkt, rating, ts, bull):
    """AI 宏 9 规则删线层判定: 返回 True = 该信号被过滤(命中 8 键 或 _bt_in_universe===false 未入样本)。
    与 queries._ai_macro_hit_filters + _bt_in_universe 同源(v1.1.0):
      - 8 键成员级 = ai_macro_hit_keys 非空(命中即删线+建议回避)
      - +1 类回测剔除 = 未入样本(债类 cgb_*/情绪 s.*/全球商品利率 g.*/港股行业 hk_*/空数组;
        board_etf_map 无 key 或该 index 无任何 ETF 有非空 track_score => _bt_in_universe=false)。
    仅买信号守卫(§23.6 MED3): 非买(sell/sell_stop_loss/band_*)不判降亏。
    is_bull 为布尔(调用处由 hs300 MA60 算好); 无状态(ts/bull None)时:
      - ts None 且属于排除类别 => 未入样本被过滤; ts None 无排除类别 => 保守保留(不过滤, 与 §23.6 空数组例外一致)。
    """
    _sig = signal or ""
    # 非买信号(卖/持有中性)不判降亏(与凯利区"只对买交易过滤"同源)
    if _sig not in _AI_MACRO_BUY_SIGNALS:
        return False
    # buy_special_filtered 归 buy_special
    _sig = "buy_special" if _sig == "buy_special_filtered" else _sig
    # +1 类未入样本: 无 track_score(排除类别, 除自我ETF例外 cgb_10y_etf)
    if ts is None:
        # cgb_10y_etf 是自我ETF唯一例外(§23.6), board_etf_map 有 key 且有 ETF 时 ts 非 None
        return True
    # 8 键命中(含 excludeSpecialBear 需 bull, 见下)
    keys = ai_macro_hit_keys(date_str, _sig, mkt, rating, ts)
    _mm = date_str[4:6] if len(date_str) >= 8 else ""
    if _sig == "buy_special" and mkt in _AI_MACRO_A_STOCK_MARKETS and not bull:
        if "excludeSpecialBear" not in keys:
            keys.append("excludeSpecialBear")
    return bool(keys)


def load_board_etf_track_score():
    """board_etf_map.json -> {index_id: top1 track_score|None}。
    _bt_in_universe = 该 index 存在任一 ETF 有非空 track_score(与 queries L861 同源)。"""
    for p in (os.path.join(REPO, "static-site", "data", "board_etf_map.json"),
              os.path.join(REPO, "data", "board_etf_map.json")):
        if os.path.exists(p):
            try:
                with open(p, encoding="utf-8") as f:
                    m = json.load(f)
                out = {}
                for iid, arr in m.items():
                    if iid in ("_meta", "_hysteresis") or not isinstance(arr, list):
                        continue
                    best = None
                    for it in arr:
                        ts = it.get("track_score") if isinstance(it, dict) else None
                        if ts is not None and (best is None or ts > best):
                            best = ts
                    out[iid] = best
                return out
            except (json.JSONDecodeError, OSError):
                return {}
    return {}


def load_board_etf_track_tier():
    """board_etf_map.json -> {index_id: top1 track_tier}(X1 键 recent 打标用, 2026-08-24)。

    与 load_board_etf_track_score 同款遍历(同一 max-ts 条目), 读其 track_tier 属性——
    保证 ts 与 tier 同源同条目(与 queries._ai_macro_track_tier_of / 回测 _build_best_etf 同口径)。
    三态归一(2026-08-24 has-track 口径统一): top1 tier=None(score<30 或 N<30 无分) → "null"
    (与回测 trades 列/首页筛选档4 一致, X1 spec 含 "null" 命中); 无带 track_score 条目 → ""
    (诚实降级不命中, 且与「概念无ETF」同串——X1 spec 只含 none/null 不含 "", 概念无ETF不被误伤)。"""
    for p in (os.path.join(REPO, "static-site", "data", "board_etf_map.json"),
              os.path.join(REPO, "data", "board_etf_map.json")):
        if os.path.exists(p):
            try:
                with open(p, encoding="utf-8") as f:
                    m = json.load(f)
                out = {}
                for iid, arr in m.items():
                    if iid in ("_meta", "_hysteresis") or not isinstance(arr, list):
                        continue
                    best = None      # (ts, tier)
                    for it in arr:
                        if not isinstance(it, dict):
                            continue
                        ts = it.get("track_score")
                        if ts is not None and (best is None or ts > best[0]):
                            best = (ts, it.get("track_tier"))
                    if best is None:
                        out[iid] = ""
                    else:
                        out[iid] = "null" if best[1] is None else str(best[1])
                return out
            except (json.JSONDecodeError, OSError):
                return {}
    return {}


def build_market_state_hs300(close_map):
    """沪深300 close 相对 MA60 状态 -> {date: bool}。无数据返 {} (保守不过滤)。"""
    hs = close_map.get("hs300")
    if not hs or len(sorted(hs)) < 60:
        return {}
    dates = sorted(hs)
    closes = [hs[d] for d in dates]
    state = {}
    for i in range(59, len(dates)):
        ma = sum(closes[i - 59: i + 1]) / 60
        state[dates[i]] = closes[i] > ma
    return state


def load_signal_daily(conn):
    """读 signal_daily 全表 -> [{'date','index_id','signal','reason'}], 按日聚合。
    2026-08-24 对错判定改「N交易日到期冻结窗」后 reason 必带: 波段减仓(sell+reason 含「波段减仓」)
    用固定 5 日窗, 其余买/卖类用默认 10 日窗(与 app/queries.py _WIN_* 参数表同语义, §22 防分叉)。"""
    rows = conn.execute(
        "SELECT date, index_id, signal, reason FROM signal_daily ORDER BY date"
    ).fetchall()
    by_date = defaultdict(list)
    for r in rows:
        by_date[r[0]].append({"index_id": r[1], "signal": r[2], "reason": r[3]})
    return by_date


def load_index_close(conn):
    """index_daily -> {index_id: {date: close}}(含 g./s. 前缀走 daily_metric/score_daily)。"""
    close_map = {}
    rows = conn.execute(
        "SELECT index_id, date, close FROM index_daily WHERE close IS NOT NULL ORDER BY date"
    ).fetchall()
    for r in rows:
        close_map.setdefault(r[0], {})[r[1]] = r[2]

    # 情绪/动态指标(g./s. 前缀)走 daily_metric/score_daily 值(与 queries.py L870-883 同源)
    for prefix, table, idcol in (("g.", "daily_metric", "metric_id"), ("s.", "score_daily", "score_id")):
        try:
            rows = conn.execute(
                f"SELECT {idcol}, date, value FROM {table} WHERE value IS NOT NULL ORDER BY date"
            ).fetchall()
        except sqlite3.OperationalError:
            continue
        for r in rows:
            close_map.setdefault(prefix + r[0], {})[r[1]] = r[2]
    return close_map


def load_trades():
    """返回 (trades_by_date, mode_label)。
    trades_by_date: {signal_date: [ {signal, index_id, return_pct, mode, market_state, rating} ]}
    读 static-site/data/signal_kelly_trades.json(export 最新版), 回退 data/(根目录)。
    """
    p = os.path.join(REPO, "static-site", "data", "signal_kelly_trades.json")
    if not os.path.exists(p):
        p2 = os.path.join(REPO, "data", "signal_kelly_trades.json")
        if os.path.exists(p2):
            p = p2
        else:
            raise FileNotFoundError("signal_kelly_trades.json 未找到 (static-site/data/ 和 data/ 都没有)")

    # trade 行字段: schema 实际 28 列(2026-11-24 起), 单一事实源 = signal_kelly_backtest.TRADE_FIELDS(顶部 import)。
    # 若列序与 trades.json 漂移 → 后续列整体前移, t["rating"] 读到 market_tier 字符串, by_grade
    # 回测桶/评级类过滤键全部静默失效。改为单源后不再各自硬编码(2026-08-23/09-15 两次同款病灶)。
    FIELD = list(TRADE_FIELDS)
    IDX = {f: i for i, f in enumerate(FIELD)}

    with open(p, encoding="utf-8") as f:
        data = json.load(f)

    by_date = defaultdict(list)  # date -> [trades]
    quad = data.get("quadrants", {})
    for qname, qdata in quad.items():
        if not isinstance(qdata, dict):
            continue
        for mode, arr in qdata.items():
            if not isinstance(arr, list):
                continue
            for tr in arr:
                if not isinstance(tr, list):
                    continue
                if len(tr) != len(FIELD):
                    raise ValueError(
                        f"signal_kelly_trades.json 列数漂移: trade 行 {len(tr)} 列 != TRADE_FIELDS {len(FIELD)} 列 "
                        f"(疑似 trades.json 由旧版 schema 生成, 静默 continue 会空化 recent.gr/回测桶, 见 "
                        f"docs/kelly/analysis/ov-parity-fail-rootcause-20260916.md)")
                d = tr[IDX["signal_date"]]
                by_date[d].append({
                    "signal": tr[IDX["signal"]],
                    "index_id": tr[IDX["index_id"]],
                    "return_pct": tr[IDX["return_pct"]],
                    "mode": mode,
                    "market_state": tr[IDX["market_state"]],
                    "rating": tr[IDX["rating"]],
                    "track_score": tr[IDX["track_score"]],  # 2026-08-15 AI宏过滤需用
                    # 2026-12-03 监控卡「MA3连3日」开关: 成交冻结 MA3 打标(第 28 列,
                    # 单一事实源 app/ma3.py, 与首页/lab post 口径逐字一致: 只剔 hit, miss/na 保留)
                    "ma3": tr[IDX["ma3"]],
                    "quad": qname,
                })
    return by_date, data.get("generated_at", "")


# ── AI 宏过滤层(监控卡开关联动) ─────────────────────────────────────────────────
# 「AI降亏过滤」开关开启时, 打点侧只统计**未命中删线**的信号(命中 8 键或未入样本的被过滤),
# 让监控数据同步反映过滤后的实际(§23.3 举一反三: 首页/凯利区已各自实现同一删线层)。
# 回测侧/实盘侧共用同一判词 signal_ai_filtered, 仅评级/ts/bull 来源不同(诚实标注双源差异)。

class FilterCtx(object):
    """过滤判定依赖的上下文(Single source):
      - market_map: {index_id: raw_market} (来自 config/indicators.yaml, 含 "a"/"hk"/"concept"...)
      - ts_map: {index_id: top1 track_score|None} (来自 board_etf_map)
      - tier_map: {index_id: top1 track_tier|None} (来自 board_etf_map; X1 键 recent 打标用, 2026-08-24)
      - bull_state: {date: bool} (hs300 MA60 多头态; 缺省空=保守不过滤)
      - mkt_of(iid) / bull_of(date) / ts_of(iid) / tt_of(iid) 提供索引级映射。
    """

    def __init__(self, market_map, ts_map=None, bull_state=None, tier_map=None):
        self.market_map = market_map or {}
        self.ts_map = ts_map or {}
        self.tier_map = tier_map or {}
        self.bull_state = bull_state or {}

    def mkt_of(self, iid):
        raw = self.market_map.get(iid)
        if not raw:
            # g./s. 前缀(情绪/全球指标)与 hk_* 等无 indicators 项时按前缀推断
            if iid and iid.startswith(("hsi", "hscei", "hstech")):
                return "mkt_hk"
            if iid and (iid.startswith("hk_") or iid.startswith("cgb_") or iid.startswith("s.")):
                return "mkt_hk"  # 排除类别, 未入样本先拦
            return ""
        # indicators.yaml 的 market 是原始值(非 mkt_ 前缀), 映射为大类象限
        m = MARKET_QUAD_MAP.get(raw, "")
        return ("mkt_" + raw) if not m else m

    def ts_of(self, iid):
        return self.ts_map.get(iid)

    def tt_of(self, iid):
        """top1 ETF 跟踪档位(strong/related/approx/none/null, loader 已三态归一);
        无映射/"" → "" 不命中(X1 判定用; "null"=极弱/无分档, 2026-08-24 起命中 X1 与回测同口径)。"""
        return self.tier_map.get(iid) or ""

    def bull_of(self, date_str):
        # 取 <= 信号日最近的 MA60 状态; 无给定日则向前找
        if not self.bull_state:
            return True
        d = date_str
        guard = 0
        while d and d not in self.bull_state and guard < 30:
            guard += 1
            try:
                dt = datetime(int(d[0:4]), int(d[4:6]), int(d[6:8]))
                d = (dt - timedelta(days=1)).strftime("%Y%m%d")
            except Exception:
                d = None
                break
        return self.bull_state.get(d, True) if d else True

    def is_filtered(self, date_str, signal, iid, rating=None):
        """该信号是否被 AI 宏删线过滤(True=过滤)。rating 可自外部注入(回测取 frozen, 实盘取 grade_map)。"""
        mkt = self.mkt_of(iid)
        ts = self.ts_of(iid)
        bull = self.bull_of(date_str)
        return signal_ai_filtered(date_str, signal, mkt, rating, ts, bull)


# ── T3-2(2026-08-23) AI降亏 7 模式·recent 明细块(前端组集数据层) ─────────────────
# 【目的】监控卡接入 7 模式下拉(T3-1 lab/弹窗同款交互): 后端不为 7 模式各预切一份 bank
#   (26.5MB×7 体积灾难), 改为打点「近 N 日逐信号明细」(每键命中标注+回测/实盘胜负), 前端按
#   所选模式组集后复刻聚合链(bucket 去重→rolling_win_rates→_derive_daily_series)。
#   可行性已验证: 前端两图只消费 accuracy.rolling + overfit.daily_by_win/daily_by_dim;
#   daily 曲线=_derive_daily_series 纯滚动胜率偏差派生(current_risk 参数未被引用),
#   d2(OOS)/d3(参数扰动)/d4(象限退化)是回测级重算但不进前端渲染链路(仅预警主口径)。
# 【口径】明细命中键 = v1.1.2 四档口径(与 queries._ai_macro_hit_filters 同源), 与老 filtered bank
#   的 MA60 口径(历史遗留, §23.7⑤ 已上报)存在 excludeSpecialBear 微差 —— v1.1.5 起默认 new14 走
#   组集(recent 明细逐信号打标→前端组集), 仅 p8 对照档走 filtered bank 现有数字不变
#   (新交互无现网行为可对齐), tooltip 诚实标注。
# 【信号级子集】老键中依赖 price_bin(bpb)/ETF相关性(etf) 的组件信号级不可判, 降级跳过
#   (与 queries greedy15/r7 同原则, 首页 ai_macro.filters 同为信号级子集口径, 公示已声明)。
# 【打标键集合】= common.js _KELLY_FADE_MODE_PRESETS 7 模式 keys 并集 + bullAuxBackupStop(独立开关)。
#   ⚠同步纪律: common.js 预设增改模式时本集合必须同步(§23.8 关联更新), 否则新模式组集缺键。
RECENT_KEYS = [
    # p8 ∪ p9 基座(8键 + 候选1)
    "excludeSpecialBear", "n2NovSpecialIndustry", "janMidRating", "janMidSpecial",
    "k2c5HkChase", "r7MayReinforced", "excludeAuxCross", "greedy15", "bullAuxBackupStop",
    # a9/b9/c9 增量(T1 新键 + k3)
    "t1LowTurnSpecial", "q1QvixLowPct", "m1MarginDownBull", "v1HighVol20", "r1VolRatioLow",
    "k3ConceptBuy", "r2bSpecialGlobal", "r2gLowRatingQ3", "n1NorthOutflow", "d1LowDivYield",
    "h1VolChgHighA", "p1LowDivBackup",
    # new14/new18 增量(老键: 5月族/下降期备选/greedy7/v4f + NEW18 北向流出×概念类)
    #   n2NorthOutConcept 2026-08-23 收尾补列(reviewer 终审 FAIL 单点): 原 25 键漏列 →
    #   recent_hit_keys 双重门控(_pk in RECENT_KEYS)致 NEW18 组集该键恒 false, 人口偏松。
    #   补列后走 lr.rule_hit T1 分支自动判定(特征=north_d20, loss_rules.py N2 规格单源)。
    "r10May6NonMay", "declinePhaseSpecial", "greedy7", "v4f", "n2NorthOutConcept",
    # new15 增量(mine29c 2026-08-24 用户拍板): X1 整剔 track_tier=none/null 象限(loss_rules.py 规格单源,
    #   tier_map=board_etf_map top1 跟踪档位, 2026-08-24 起三态归一含 "null"), 供监控卡 new15 模式组集;
    #   不加则组集缺键人口偏松(同 n2 教训)。
    "excludeTierNone",
]
# 明细覆盖交易日数(≥ SURFACE_DAYS=200 + 最大统计窗口 100 + 余量; 前端滚动窗口最长 100 日)
RECENT_DAYS = 340
# hs300 四档短码(明细行 tier 字段, 省体积: 中文档名 10B+ → 1 字符)
_TIER_CODES = {"牛市·主升": 1, "上升期": 2, "下降期": 3, "熊市·主跌": 4}


def load_market_tier_map():
    """market_tier_history.json(export 链 queries.market_tier_history 同源产物) ->
    (tier_map, ma60_map): {date: tier_str} / {date: bool}。文件缺失/损坏返回 ({}, {})。
    供 recent 明细的 v1.1.2 四档判定(与 queries tier_of/ma60_bull_of 同源, §22)。"""
    for p in (os.path.join(REPO, "static-site", "data", "market_tier_history.json"),
              os.path.join(REPO, "data", "market_tier_history.json")):
        if os.path.exists(p):
            try:
                with open(p, encoding="utf-8") as f:
                    arr = json.load(f)
                tier_map, ma60_map = {}, {}
                for r in arr if isinstance(arr, list) else []:
                    if r and r.get("date"):
                        tier_map[str(r["date"])] = r.get("tier") or ""
                        ma60_map[str(r["date"])] = bool(r.get("ma60_bull"))
                return tier_map, ma60_map
            except (json.JSONDecodeError, OSError):
                return {}, {}
    return {}, {}


def _recent_map_lookup(m, date_str, default):
    """<= date_str 最近日查找(对齐 queries._ai_macro_tier_at 的 bisect_right 语义)。"""
    if not m:
        return default
    d = date_str
    guard = 0
    while d and guard < 40:
        if d in m:
            return m[d]
        guard += 1
        try:
            dt = datetime(int(d[0:4]), int(d[4:6]), int(d[6:8]))
            d = (dt - timedelta(days=1)).strftime("%Y%m%d")
        except Exception:
            return default
    return default


def load_loss_rules_recent():
    """loss_rules.py 单源 + 特征序列(T1 20新键判定用; 与 queries._ai_macro_loss_rules 同源加载)。
    返回 (module|None, feat_at)；module 缺失/特征缺失均降级(新键不打标, 不阻断主链路)。
    ⚠特征文件显式走 REPO 双路回退(2026-08-23 收尾修复): loss_rules.load_features 默认按自身位置
    ../static-site/data 找, worktree/异 cwd 跑会静默落空 → T1 特征类新键全部不打标(组集人口偏松,
    无报错难察觉)。与 load_market_tier_map/load_trades 同款 REPO 回退风格根治。"""
    try:
        import importlib.util
        mod_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "loss_rules.py")
        spec = importlib.util.spec_from_file_location("loss_rules", mod_path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["loss_rules"] = mod
        spec.loader.exec_module(mod)
        feats = None
        for fp in (os.path.join(REPO, "static-site", "data", "kelly_loss_features.json"),
                   os.path.join(REPO, "data", "kelly_loss_features.json")):
            if os.path.exists(fp):
                feats = mod.load_features(fp)
                break
        return mod, mod.make_feat_at(feats)
    except Exception:
        return None, (lambda name, date: None)


def recent_hit_keys(date_str, signal, mkt, rating, ts, tier, ma60_bull, lr, feat_at, track_tier=""):
    """recent 明细行命中键判定(v1.1.2 四档口径, 逐字对齐 queries._ai_macro_hit_filters 信号级子集):
    8键(excludeSpecialBear=四档) + bullAuxBackupStop + 备选键(legacyMa60/declinePhase;
    excludeSpecialBearCyb 无 cyb tier 数据源不打标, 诚实降级) + T1 新键(loss_rules.rule_hit 单源,
    track_tier=X1 键 recent 打标用, 2026-08-24)。
    仅买信号守卫(MED3); tier 仅 A股类注入(对齐 queries L812); bpb/etf 组件降级跳过。返回键名列表。"""
    _sig = signal or ""
    if _sig not in _AI_MACRO_BUY_SIGNALS:
        return []
    _sig_n = "buy_special" if _sig == "buy_special_filtered" else _sig
    _mm = date_str[4:6] if len(date_str) >= 8 else ""
    try:
        _dd = int(date_str[6:8])
    except (ValueError, IndexError):
        _dd = 0
    _wd = _ai_weekday(date_str) if date_str else -1
    _q = _ai_quarter(_mm)
    _is_a = mkt in _AI_MACRO_A_STOCK_MARKETS
    _tier = (tier or "") if _is_a else ""
    _f = []
    # 1 n2
    if _sig_n == "buy_special" and _mm == "11" and mkt == "mkt_industry":
        _f.append("n2NovSpecialIndustry")
    # 2 excludeSpecialBear(v1.1.2 主键, 四档)
    if _sig_n == "buy_special" and _is_a and _tier in ("熊市·主跌", "下降期"):
        _f.append("excludeSpecialBear")
    # 2b legacyMa60Special(备选, 老 MA60 语义)
    if _sig_n == "buy_special" and _is_a and not ma60_bull:
        _f.append("legacyMa60Special")
    # 2c declinePhaseSpecial(备选, 下降期×buy_special×全市场)
    if _sig_n == "buy_special" and _tier == "下降期":
        _f.append("declinePhaseSpecial")
    # 2d excludeSpecialBearCyb: 无 cyb tier 数据源, 明细不打标(诚实降级)
    # 2e bullAuxBackupStop(+1 候选1: 牛市·主升×辅买/备买, 四档)
    if _sig in ("buy_aux", "buy_backup") and _tier == "牛市·主升":
        _f.append("bullAuxBackupStop")
    # 2f k2c5HkChase
    if _sig_n in ("buy_special", "buy_backup") and mkt == "mkt_hk":
        _f.append("k2c5HkChase")
    # 3 janMidRating / 4 janMidSpecial
    if _mm == "01" and 11 <= _dd <= 20 and rating == "mid":
        _f.append("janMidRating")
    if _sig_n == "buy_special" and _mm == "01" and 11 <= _dd <= 20:
        _f.append("janMidSpecial")
    # 5 r7MayReinforced(bpb vlow 组件降级跳过)
    if ((mkt == "mkt_a" and _mm == "05") or (rating == "mid" and _mm == "05")
            or (_sig_n == "buy_special" and _mm == "11" and mkt == "mkt_industry")
            or (_sig_n == "buy_special" and _mm == "11" and _wd == 0)):
        _f.append("r7MayReinforced")
    # 6 excludeAuxCross
    if _sig_n == "buy_aux" and (_mm == "03" or _mm == "05"):
        _f.append("excludeAuxCross")
    # 7 greedy15(bpb/q 组件降级跳过, 与 queries L896-907 逐字同)
    if ((_sig_n == "buy_special" and _mm == "05")
            or (_sig_n == "buy_special" and _mm == "11" and mkt == "mkt_concept")
            or (_sig_n == "buy_special" and _mm == "03")
            or (_sig_n == "buy_aux" and _mm == "01")
            or (_sig_n == "buy" and _mm == "01")
            or (_mm == "03" and _wd == 2 and mkt == "mkt_concept" and rating == "low")
            or (_sig_n == "buy_aux" and _mm == "12" and ts is not None and ts < 50)
            or (_sig_n == "buy_aux" and _mm == "05")
            or (_sig_n == "buy_special" and _mm == "11" and mkt == "mkt_industry")
            or (_mm == "04" and _wd == 1 and mkt == "mkt_concept" and ts is not None and ts < 50)
            or (mkt == "mkt_global" and _q == 1 and _sig_n == "buy_aux" and rating == "low")
            or (_sig_n == "buy_special" and _mm == "09" and _wd == 2)):
        _f.append("greedy15")
    # new14/new18 增量老键(信号级可判组件; bpb/etf 组件降级跳过, 对齐 queries 降级原则)
    if _mm == "05":
        _f.append("r10May6NonMay")   # r10 组件1 {mm:"05"}
    if _sig_n == "buy_special" and _mm == "11" and mkt == "mkt_industry":
        _f.append("r10May6NonMay")   # r10 组件3
    if _sig_n == "buy_special" and _mm == "11" and _wd == 0:
        _f.append("r10May6NonMay")   # r10 组件4
    if _sig_n == "buy_special" and _mm == "03" and mkt == "mkt_industry":
        _f.append("r10May6NonMay")   # r10 组件6
    if _mm == "03" and _wd == 2 and _sig_n == "buy_aux":
        _f.append("r10May6NonMay")   # r10 组件7
    # k3ConceptBuy(NEW14 成员; RECENT_KEYS 已登记但此前漏判定谓词=恒 false, 2026-08-26 补:
    # 与 queries._ai_macro_hit_filters 同病灶第三处登记点闭环 §23.2③, 口径逐字同款 buy×mkt_concept)
    if _sig_n == "buy" and mkt == "mkt_concept":
        _f.append("k3ConceptBuy")
    if _sig_n == "buy_special" and _mm == "05":
        _f.append("greedy7")   # greedy7 组件1
    if _sig_n == "buy_special" and _mm == "11" and mkt == "mkt_concept":
        _f.append("greedy7")   # 组件2
    if _sig_n == "buy_special" and _mm == "03":
        _f.append("greedy7")   # 组件3
    if _sig_n == "buy_aux" and _mm == "01":
        _f.append("greedy7")   # 组件4
    if _sig_n == "buy" and _mm == "01":
        _f.append("greedy7")   # 组件6
    if _mm == "03" and _wd == 2 and mkt == "mkt_concept" and rating == "low":
        _f.append("greedy7")   # 组件7
    # v4f 组件 {buy,06,wd2,etf:related}: etf 相关性信号级不可判 → 整键降级不打标(new18 组集该键恒 false)
    # T1 20 新键(loss_rules 单源; rating/ts 语义对齐 queries._ai_macro_hit_new_keys)
    if lr is not None:
        _c = {"sig": _sig, "mkt": lr.MKT_LONG2SHORT.get(mkt, ""), "tier": _tier,
              "track_tier": track_tier or "",
              "date": date_str, "smonth": _mm, "rating": rating or "", "ts": ts, "feat_at": feat_at}
        _have = set(_f)
        for _pk in lr.NEW_KEYS_PROD:
            if _pk in _have:
                continue
            try:
                if _pk in RECENT_KEYS and lr.rule_hit(_pk, _c):
                    _f.append(_pk)
            except Exception:
                continue
    # 只保留 RECENT_KEYS 集合内的键(老键判定产生的键若不在集合=组集用不到, 丢弃省体积)
    return [k for k in _f if k in _RECENT_KEY_SET]


_RECENT_KEY_SET = set(RECENT_KEYS)


def build_recent_block(by_date_raw, close_map, trades_by_date_raw, grade_map, latest_signal, ctx,
                       tier_map, ma60_map, lr, feat_at):
    """近 RECENT_DAYS 日逐信号明细(前端 7 模式组集数据层)。

    行结构(字段名压缩省体积):
      d=signal_date  i=index_id  s=signal(买5类+卖2类; band_hold/情绪类对曲线无贡献不打)
      g=实盘评级(grade_map high/mid/low|null, 实盘桶 by_grade 用)
      t=track_score(ctx.ts_of(index 级 board_etf_map top1); null=未入样, 过滤判定+top-K 用)
      tier=hs300四档短码(0=非A股类/无数据 1=牛市·主升 2=上升期 3=下降期 4=熊市·主跌)
      k=命中键"|"-join(空串=无; v1.1.2 四档口径, 见 recent_hit_keys)
      w=[A,F,G] 回测胜负 1/0(null=该 mode 无基笔; bucket_backtest_trades 同款 (mode,d,i,s) 去重)
      gr=回测交易冻结 rating(high/mid/low|null, 回测桶 by_grade 用)
      v=实盘胜负 1/0(null=不计入; bucket_actual 同款条件链: band_hold/非买非卖/未入样/无收盘/当日)
    返回 {"days": RECENT_DAYS, "latest": latest_signal, "keys": RECENT_KEYS, "rows": [...]}。
    """
    all_dates = sorted(by_date_raw.keys())
    recent_dates = set(all_dates[-RECENT_DAYS:]) if all_dates else set()
    # 回测侧 w/gr: per (d, i, s) first-wins per mode(bucket_backtest_trades seen 去重同款)
    bt_map = {}
    for d in sorted(trades_by_date_raw.keys()):
        if d not in recent_dates:
            continue
        seen = set()
        for t in trades_by_date_raw.get(d, []):
            mode = t.get("mode")
            if mode not in AFG_MODES:
                continue
            key = (d, t.get("index_id"), t.get("signal"))
            dk = (mode,) + key
            if dk in seen:
                continue
            seen.add(dk)
            ent = bt_map.setdefault(key, {"w": {}, "gr": None})
            if mode not in ent["w"]:
                ent["w"][mode] = 1 if (t.get("return_pct") or 0) > 0 else 0
                # gr 守卫(与 bucket_backtest_trades by_grade 同款 in 校验): 2026-08-23 收尾修复——
                # 原历史遗留=load_trades FIELD 21 项 vs trades schema 24 项(rating 实在 index 23),
                # t["rating"] 读到 market_tier 字符串 → 校验恒 None(by_grade 回测桶空+评级类过滤键失效)。
                # FIELD 已补齐 market_tier 三兄弟(§23.7⑤ 上报后用户确认修), gr 正常取冻结评级。
                if ent["gr"] is None and t.get("rating") in ("high", "mid", "low"):
                    ent["gr"] = t.get("rating")
    # 实盘侧 v: bucket_actual 单信号判定(条件链逐字对齐 L649-684)
    latest_close = {}
    for iid, m in close_map.items():
        if m:
            latest_close[iid] = m[max(m.keys())]
    rows = []
    for d in all_dates[-RECENT_DAYS:]:
        for s in by_date_raw.get(d, []):
            sig = s.get("signal")
            iid = s.get("index_id")
            is_sell = sig in SELL_SIGNALS
            if not is_sell and sig not in _BUY_SIG_SET and sig != "buy_special_filtered":
                continue  # band_hold/情绪类等: bucket_actual/过滤链均不计, 不打
            # 实盘胜负(bucket_actual 条件链)
            v = None
            if sig == "band_hold":
                v = None
            else:
                sig_n = "buy_special" if sig == "buy_special_filtered" else sig
                is_sell_n = sig_n in SELL_SIGNALS
                ok = True
                if not is_sell_n:
                    if sig_n not in BUY_SIGNALS or ctx.ts_of(iid) is None:
                        ok = False
                if ok:
                    cm = close_map.get(iid)
                    sig_close = cm.get(d) if cm else None
                    today_close = latest_close.get(iid)
                    if sig_close is None or today_close is None or d >= latest_signal:
                        ok = False
                    else:
                        since_ret = (today_close - sig_close) / sig_close
                        v = 1 if ((since_ret < 0) if is_sell_n else (since_ret > 0)) else 0
            # 命中键(v1.1.2 四档)
            mkt = ctx.mkt_of(iid)
            rating = grade_map.get((iid, sig),
                                   grade_map.get((iid, "buy_special" if sig == "buy_special_filtered" else sig), ""))
            tier = _recent_map_lookup(tier_map, d, "")
            ma60 = _recent_map_lookup(ma60_map, d, True)
            keys = recent_hit_keys(d, sig, mkt, rating, ctx.ts_of(iid), tier, ma60, lr, feat_at,
                                   track_tier=ctx.tt_of(iid))
            bt = bt_map.get((d, iid, sig))
            rows.append({
                "d": d, "i": iid, "s": sig,
                "g": rating if rating in ("high", "mid", "low") else None,
                "t": ctx.ts_of(iid),
                "tier": _TIER_CODES.get(tier, 0),
                "k": "|".join(keys),
                "w": [(bt or {}).get("w", {}).get(m) for m in AFG_MODES],
                "gr": (bt or {}).get("gr"),
                "v": v,
            })
    return {"days": RECENT_DAYS, "latest": latest_signal, "keys": RECENT_KEYS, "rows": rows}


def filter_trades_by_date(trades_by_date, ctx, mode_filt=None):
    """过滤回测交易: 只保留 not signal_ai_filtered 的交易(仍按 mode 区分, 不破坏 A/F/G 差异)。
    回测 rating 用交易冻结值; track_score 用交易冻结值(优先)否则 ctx.ts_map。
    返回新的 trades_by_date(未改原 dict)。"""
    out = {}
    for d, lst in trades_by_date.items():
        kept = []
        for t in lst:
            if mode_filt is not None and t["mode"] not in mode_filt:
                continue
            ts = t.get("track_score")
            if ts is None:
                ts = ctx.ts_of(t.get("index_id"))
            rating = t.get("rating")
            if ctx.is_filtered(str(d), t.get("signal"), t.get("index_id"), rating):
                continue
            kept.append(t)
        if kept:
            out[d] = kept
    return out


def filter_actual_by_date(by_date, ctx, grade_map):
    """过滤实盘信号: 只保留 not signal_ai_filtered 的信号。
    实盘评级 = grade_map[(iid, sig)](signal_stats 当前 10d score 分档, 与 _ai_macro_rating_of 同源诚实标注)。
    返回新的 by_date(未改原 dict)。"""
    out = {}
    for d, lst in by_date.items():
        kept = []
        for s in lst:
            sig = s.get("signal")
            iid = s.get("index_id")
            rating = grade_map.get((iid, sig), grade_map.get((iid, "buy_special" if sig == "buy_special_filtered" else sig), ""))
            if ctx.is_filtered(str(d), sig, iid, rating):
                continue
            kept.append(s)
        if kept:
            out[d] = kept
    return out


# ── MA3连3日过滤层(监控卡开关联动, 2026-12-03) ─────────────────────────────
# 「MA3连3日」开关开启时, 统计人口剔除命中 MA3 连3日下跌的样本(与首页 tds_home_ma3 /
# 凯利 lab post 口径逐字一致: 只剔 ma3=="hit", miss/na/空 一律保留; post 口径=先选样再剔除、不补位)。
# 回测侧取成交冻结的 ma3 列(TRADE_FIELDS 第 28 列, 单一事实源 app/ma3.py, 前端不重算 §5.4⑦);
# 实盘侧(overfit load_signal_daily 只有 DB 信号, 无历史冻结 ETF)按同一笔「信号日+标的+信号类型」
# 回测成交的 ma3 状态打标 —— 与回测同源同一只成交 ETF; 找不到对应成交 = 不可判, 保留(na 同义)。
def filter_trades_by_ma3(trades_by_date, mode_filt=None):
    """剔除 ma3=="hit" 的回测成交(保留 miss/na/空)。返回新的 trades_by_date(未改原 dict)。"""
    out = {}
    for d, lst in trades_by_date.items():
        kept = []
        for t in lst:
            if mode_filt is not None and t["mode"] not in mode_filt:
                continue
            if str(t.get("ma3") or "").strip().lower() == "hit":
                continue
            kept.append(t)
        if kept:
            out[d] = kept
    return out


def build_ma3_status_index(trades_by_date):
    """(signal_date, index_id, signal) -> ma3 状态。ma3 是基笔级常量(10 模式共享),
    取首个即可; 供实盘信号按同一笔成交的冻结 MA3 状态过滤。"""
    idx = {}
    for d, lst in trades_by_date.items():
        for t in lst:
            key = (str(d), t.get("index_id"), t.get("signal"))
            idx.setdefault(key, t.get("ma3"))
    return idx


def filter_actual_by_ma3(by_date, ma3_index):
    """实盘信号按回测成交冻结 MA3 状态剔除 hit(找不到对应成交=不可判=保留, 与 na 同义)。"""
    out = {}
    for d, lst in by_date.items():
        kept = []
        for s in lst:
            m = ma3_index.get((str(d), s.get("index_id"), s.get("signal")))
            if str(m or "").strip().lower() == "hit":
                continue
            kept.append(s)
        if kept:
            out[d] = kept
    return out


# ── top-K 保留集(监控卡 K 档, 与首页/凯利 top-K 同口径 §23.6) ───────────────
# K档 × 降亏开关两开关独立(2026-08-16 用户拍板修改原方案): K 档基于「人口」信号集做 top-K,
#   人口由调用方决定 —— 全信号(by_date_raw) 或 降亏过滤后(by_date_filt)。降亏开=前端读 filtered_by_k
#   (过滤人口 top-K), 降亏关=前端读 by_k(全信号人口 top-K)。K 独立可用, 不依赖降亏开关。
def build_topk_kept_map(by_date, ctx, grade_map, k):
    """在给定人口信号集上按 signal_date 分组 quality 序取前 k(top-K 保留集)。
    人口由调用方决定 = 全信号 by_date_raw(by_k 档) 或 降亏过滤后 by_date_filt(filtered_by_k 档)。
    排序口径(与首页 _posCapSortedFn / lab top-K 同源, §23.6): track_score DESC → rating(高>中>低>空)
    → signal(备买>主买>辅买>追买); 仅 buy 类信号(buy/buy_aux/buy_special/buy_backup, 卖/波段不入位)。
    返 {(signal_date_str, index_id, signal)} 保留集(实盘侧 top-K 与回测侧同批基笔, 1:1 对齐首页语义)。"""
    by_signal_date = defaultdict(list)
    for d, lst in by_date.items():
        for s in lst:
            sig = s.get("signal")
            if sig not in _BUY_SIG_SET:
                continue
            iid = s.get("index_id")
            # track_score: 信号冻结值优先, 否则 ctx.ts_map(board_etf_map)
            ts = s.get("track_score")
            if ts is None:
                ts = ctx.ts_of(iid)
            # P2 修法①: 排除未入样信号(ts=None, 债类/情绪/全球商品利率/港股行业/空数组等无 track_score,
            #   board_etf_map 无 key 或该 index 无任何 ETF 有非空 track_score => _bt_in_universe=false)。
            # 与首页 _posCapSortedFn 人口(_bt_in_universe !== false)同人口(§23.6),
            # 真正做到 top-K 与首页 AI仓位建议同口径(by_k/filtered_by_k 均只从已入样信号选)。
            if ts is None:
                continue
            rating = s.get("rating") or grade_map.get(
                (iid, sig), grade_map.get((iid, "buy_special" if sig == "buy_special_filtered" else sig), ""))
            by_signal_date[d].append({"iid": iid, "sig": sig, "ts": ts, "rating": rating})
    kept = set()
    for d, items in by_signal_date.items():
        items.sort(key=lambda t: (-(t["ts"] if t["ts"] is not None else -1),
                                   _TOPK_RC.get(t["rating"], 3),
                                   _TOPK_SC.get(t["sig"], 9)))
        for it in items[:k]:
            _sig = "buy_special" if it["sig"] == "buy_special_filtered" else it["sig"]
            kept.add((str(d), it["iid"], _sig))
    return kept


def filter_trades_by_kept(trades_by_date, kept):
    """回测交易按保留集过滤: 只留 (signal_date, index_id, signal) 在 kept 内的交易。"""
    out = {}
    for d, lst in trades_by_date.items():
        new = [t for t in lst if (str(d), t.get("index_id"), t.get("signal")) in kept]
        if new:
            out[d] = new
    return out


def filter_by_date_by_kept(by_date, kept):
    """实盘信号按保留集过滤: 只留 (signal_date, index_id, signal) 在 kept 内的信号。"""
    out = {}
    for d, lst in by_date.items():
        new = [s for s in lst if (str(d), s.get("index_id"), s.get("signal")) in kept]
        if new:
            out[d] = new
    return out


# ── 口径打点 ──────────────────────────────────────────────────────────────────
def _win(sig):
    """单笔是否命中方向。回测口径: return_pct>0 = 对。"""
    return (sig.get("return_pct") or 0) > 0


def bucket_backtest_trades(trades_by_date, dates):
    """按 signal_date 桶回测口径: 每日 {'total':{n,win,win_rate}, by_mode:{A:{..},F:..,G:..},
    by_signal:{..}, by_grade:{high/mid/low}}。
    只统计记入总体的模式(A/F/G)。其余模式按 AFG_MODES 过滤。

    去重(2026-08-15, 需求4): 同一笔交易(signal_date+index_id+signal)会按 16 象限 × mode 重复出现在
    trades_by_date 多个位置, 累计 ~11.85 倍虚高。此处按 (mode, signal_date, index_id, signal) 去重,
    每笔交易在**同一种卖出模式内只计一次**(去掉跨象限重复), 但保留 A/F/G 卖出模式差异(三者 return_pct
    不同、语义为三种独立卖出策略, 不可合并)。
    效果验证: 去重后 win_rate=55.71% 与现状 55.70% 一致(等权平均同比例缩), n 90048→22794(去掉 ~4x 跨象限重复)。
    注意: 本函数仅用于**滚动准确率曲线**, 不影响 4 维风险分(D2/D4 用原始 trades_by_date 全象限聚合)。
    """
    out = {}
    all_dates = sorted(trades_by_date.keys())
    for d in all_dates:
        trades = trades_by_date[d]
        n = win = 0
        by_mode = defaultdict(_bucket_new)
        by_signal = defaultdict(_bucket_new)
        by_grade = defaultdict(_bucket_new)
        seen = set()  # (mode, date, index_id, signal) 去重
        for t in trades:
            mode = t["mode"]
            sig = t["signal"]
            if mode not in AFG_MODES:
                continue
            dk = (mode, d, t["index_id"], sig)
            if dk in seen:
                continue
            seen.add(dk)
            hit = _win(t)
            n += 1
            if hit:
                win += 1
            _bucket_add(by_mode[mode], hit)
            if sig in ("buy", "buy_aux", "buy_special", "buy_backup"):
                _bucket_add(by_signal[sig], hit)
            elif sig in SELL_SIGNALS:
                _bucket_add(by_signal[sig], hit)
            g = t.get("rating")
            if g in ("high", "mid", "low"):
                _bucket_add(by_grade[g], hit)
        out[d] = {
            "total": _bucket_final(n, win),
            "by_mode": {m: by_mode[m] for m in AFG_MODES if by_mode[m]["n"]},
            "by_signal": {k: v for k, v in by_signal.items() if v["n"]},
            "by_grade": {k: v for k, v in by_grade.items() if v["n"]},
        }
    return out


def load_signal_grade_map():
    """实盘评级映射: {(index_id, signal): high|mid|low}。

    基于 static-site/data/signal_stats.json 的 [index_id][signal]['10d']['score'](最近10日滚动 score 0-1),
    按与回测同源阈值(0.75/0.55, 见 signal_kelly_backtest.py RATING_HIGH/RATING_MID)分档。
    ⚠ 诚实标注(§5.1): 实盘评级是「当前 score 快照」分档(signal_stats 只存最近10日 score, 无历史逐日 score),
    回测评级是「生成时 score」固化 — 两者时间轴不完全一致(实盘按当前分档统一套用全部历史信号)。
    """
    p = os.path.join(REPO, "static-site", "data", "signal_stats.json")
    if not os.path.exists(p):
        p2 = os.path.join(REPO, "data", "signal_stats.json")
        if os.path.exists(p2):
            p = p2
        else:
            return {}
    try:
        with open(p, encoding="utf-8") as f:
            stats = json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}
    RATING_HIGH, RATING_MID = 0.75, 0.55
    grade_map = {}
    for iid, sigs in (stats or {}).items():
        if not isinstance(sigs, dict):
            continue
        for sig, periods in sigs.items():
            if not isinstance(periods, dict):
                continue
            d10 = periods.get("10d")
            if not isinstance(d10, dict):
                continue
            score = d10.get("score")
            if not isinstance(score, (int, float)):
                continue
            if score >= RATING_HIGH:
                g = "high"
            elif score >= RATING_MID:
                g = "mid"
            else:
                g = "low"
            grade_map[(iid, sig)] = g
    return grade_map


# 对错判定「N交易日到期冻结窗」窗长表(2026-08-24 用户拍板, 与 app/queries.py _WIN_* 同语义单点对齐,
# §22 防分叉; 监控卡固定跟默认档 10 日不做切换, 前端首页才有 10/15 对照切换):
_WIN_DEFAULT_N = 10   # 买入四类+sell/sell_stop_loss 默认档(A 方法 10 日固定卖出周期)
_WIN_BAND_SELL_N = 5  # 波段减仓(sell + reason 含「波段减仓」)固定档


def bucket_actual(by_date, close_map, latest_date, grade_map=None, universe=None):
    """实盘口径按日打点: N 交易日到期冻结窗方向(2026-08-24 起, 替代原"至今"口径)。与首页 since_correct 同语义。
    到期冻结机制: 满窗(N 个后继交易日存在)=第 N 日收盘 vs 信号日收盘 定案; 未满窗=最新收盘暂计至今;
    今日信号(d>=latest_date)仍不计。波段减仓(reason 含「波段减仓」)固定 5 日窗, 其余计分信号默认 10 日窗。
    2026-08-17 方案A「实盘限定回测宇宙」: 买类只统计回测宇宙内信号, 使实盘线与回测线比同一批买入信号。
    universe = {index_id: track_score|None}(来自 board_etf_map, 同 §23.6 _bt_in_universe 判定):
      - 买信号类型必须 ∈ BUY_SIGNALS(buy/buy_aux/buy_special/buy_backup) —— 回测只测买入白名单信号(§23.6 buy_whitelist);
        卖(sell/sell_stop_loss)/情绪类/全球商品利率/港股行业等回测不测的信号剔除。
      - index 必须 _bt_in_universe=True(universe[iid] is not None, 即 board_etf_map 有 key 且有非空 track_score)。
      - band_hold 中性不计(原逻辑)。
    2026-08-17 方案B(卖类): sell/sell_stop_loss **不过滤宇宙**, 统计全部卖信号实盘实际命中率(卖后跌=对),
      无回测对照(回测交易本体全为买信号, 卖信号不独立成回测交易)。
    returns {date: {total, by_mode(占位), by_signal, by_grade}}
    """
    out = []
    all_dates = sorted(by_date.keys())
    # 最新可用收盘(未满窗暂计端兜底) + 每标的排序日期序列缓存(bisect 定位第 N 后继交易日, O(logK)/条)
    latest_close = {}
    seq_cache = {}
    for iid, m in close_map.items():
        if m:
            latest_close[iid] = m[max(m.keys())]
            seq_cache[iid] = sorted(m.keys())
    grade_map = grade_map or {}
    universe = universe or {}
    for d in all_dates:
        sigs = by_date[d]
        n = win = 0
        by_signal = defaultdict(_bucket_new)
        by_grade = defaultdict(_bucket_new)
        for s in sigs:
            sig = s["signal"]
            iid = s["index_id"]
            if sig == "band_hold":
                continue  # 中性不计
            # 2026-08-17 方案B: 卖类(sell/sell_stop_loss)不过滤宇宙, 统计全部卖信号实盘实际命中率(无回测对照);
            # 买类仍限定回测宇宙(方案A): 只统计回测会测的买入白名单信号 + 已入样(_bt_in_universe)。
            is_band_sell = (sig == "sell") and ("波段减仓" in (s.get("reason") or ""))
            n_win = _WIN_BAND_SELL_N if is_band_sell else _WIN_DEFAULT_N
            is_sell = sig in SELL_SIGNALS
            if not is_sell:
                if sig not in BUY_SIGNALS:
                    continue  # 情绪类/全球商品利率/港股行业等回测不测、非卖类, 剔除(避免 22% 命中率混入实盘总样本拉低)
                if universe.get(iid) is None:
                    continue  # 不在回测宇宙(board_etf_map 无 key 或无非空 track_score = _bt_in_universe False)
            cm = close_map.get(iid)
            if not cm:
                continue
            sig_close = cm.get(d)
            if sig_close is None:
                continue
            today_close = latest_close.get(iid)
            if today_close is None:
                continue
            if d >= latest_date:
                continue  # 今日信号无"至今"语义(与 queries.py 今日信号短路一致)
            # N 交易日到期冻结窗: 满窗=第 N 后继交易日收盘定案; 未满窗=最新收盘暂计至今
            ds = seq_cache.get(iid) or []
            i0 = bisect.bisect_right(ds, d)
            if i0 + n_win <= len(ds):
                ref_close = cm[ds[i0 + n_win - 1]]
            else:
                ref_close = today_close
            since_ret = (ref_close - sig_close) / sig_close
            # 方向判定: 买类恒看多(涨=对); 卖类(sell/sell_stop_loss 含波段减仓变体)看空(卖后跌=对, 2026-08-17 方案B)
            is_win = (since_ret < 0) if is_sell else (since_ret > 0)
            if not is_sell:
                # total 只含买类(方案A 实盘总样本=回测宇宙内买入信号); 卖类仅入 by_signal, 不混入总样本
                n += 1
                if is_win:
                    win += 1
            _bucket_add(by_signal[sig], is_win)
            g = grade_map.get((iid, sig))
            if g in ("high", "mid", "low"):
                _bucket_add(by_grade[g], is_win)
        # 2026-08-17 方案B: 日期可能只有卖类信号(total=0 但 by_signal 有值), 仍须入点以保 sell 维度曲线
        if n > 0 or by_signal:
            out.append({"date": d, "total": _bucket_final(n, win),
                        "by_signal": {k: v for k, v in by_signal.items() if v["n"]},
                        "by_grade": {k: v for k, v in by_grade.items() if v["n"]}})
    return out


def _bucket_new():
    return {"n": 0, "win": 0, "win_rate": None}


def _bucket_add(b, hit):
    b["n"] += 1
    if hit:
        b["win"] += 1


def _bucket_final(n, win):
    return {"n": n, "win": win, "win_rate": (win / n * 100) if n else None}


# ── 滚动窗口聚合 ───────────────────────────────────────────────────────────
def _bucket_at(point, key_path):
    """从每日点取某维度桶 {n,win}(key_path 如 ['total'] 或 ['by_grade','high'])。"""
    cur = point
    for k in key_path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(k)
    if not isinstance(cur, dict):
        return None
    return cur


def rolling_win_rates(daily_points, dates, windows=WINDOWS, key_path=None, min_n=20):
    """把每日 {date,total:{win_rate}} 聚合成滚动窗口序列(key_path 默认 total; 可传 ['by_grade','high'] 等)。
    返回 {w: [{date, win_rate, n}]}(仅在窗口内有 signal 的日期出现)。
    2026-08-17 用户拍板「样本数不做限制」: 完全去掉样本数下限判定, 有多少画多少;
    早期窗口不满 / 维度样本稀疏的档位照常算 win_rate(n 值照常输出, 前端看 n 判断可信度)。
    min_n 参数仅为兼容透传占位, 不再参与判定(调用方 rolling_win_rates_by_dim/_derive_daily_series 仅透传)。
    """
    points = sorted(daily_points, key=lambda x: x["date"])
    key_path = key_path or ["total"]
    out = {}
    for w in windows:
        seq = []
        for i, p in enumerate(points):
            b = _bucket_at(p, key_path)
            if not b or b.get("n", 0) == 0:
                continue
            start = max(0, i - w + 1)
            window = points[start:i + 1]
            n = sum((_bucket_at(x, key_path) or {}).get("n", 0) for x in window)
            win = sum((_bucket_at(x, key_path) or {}).get("win", 0) for x in window)
            # 不设样本数下限: 有多少画多少(2026-08-17 用户拍板)
            seq.append({"date": p["date"], "n": n, "win_rate": (win / n * 100) if n else None})
        out[w] = seq
    return out


def rolling_win_rates_by_dim(bt_buckets, act_buckets, bt_keys, act_keys, windows=WINDOWS, min_n=20):
    """多个维度的滚动聚合: {key: {bt: {w:[..]}, act: {w:[..]}}}。
    bt_buckets: {date: bt_daily[d]}   act_buckets: [ {date,total,by_signal,by_grade} ]
    样本数下限判定见 rolling_win_rates(2026-08-17 已完全去掉), 本函数仅透传 min_n 占位。
    """
    out = {}
    bt_points_list = [{"date": d, **bt_buckets[d]} for d in sorted(bt_buckets.keys())]
    act_points_list = list(act_buckets)
    for key in bt_keys:
        bt_roll = rolling_win_rates(bt_points_list, [], windows, key_path=key, min_n=min_n)
        act_roll = rolling_win_rates(act_points_list, [], windows, key_path=key, min_n=min_n) \
            if key in act_keys else {}
        out[key] = {"bt": bt_roll, "act": act_roll}
    # 仅实盘存在的维度(如 sell/sell_stop_loss 回测无)
    for key in act_keys:
        if key in out:
            continue
        if key in ("sell", "sell_stop_loss"):
            continue  # 回测侧无 sell 类, 单独处理(scroll skip)
        act_roll = rolling_win_rates(act_points_list, [], windows, key_path=key, min_n=min_n)
        out[key] = {"bt": {}, "act": act_roll}
    return out


def add_win_rate_from_daily(daily, date, wins, total):
    """工具:给某日 rolling 点注入字段。"""
    return


# ── 4 维过拟合指标 ───────────────────────────────────────────────────────────
def calc_d1_deviation(actual_series, backtest_series, window=60):
    """维度1: 回测-实盘偏离度。用最近 window 窗口内实盘胜率 vs 回测胜率。
    实盘(actual)缺样本时返回 None(数据不足)。
    """
    if not actual_series or not backtest_series:
        return None
    # 取最近有数据的实盘点
    def _last_win_rate(series):
        for p in reversed(series):
            wr = p.get("win_rate")
            if wr is not None:
                return wr
        return None
    a_wr = _last_win_rate(actual_series)
    b_wr = _last_win_rate(backtest_series)
    if a_wr is None or b_wr is None or b_wr == 0:
        return None
    dev = (a_wr - b_wr) / b_wr  # 相对偏离
    # 偏离风险分: >+10% -> 10(超预期, 低); 0~10% -> 30; -10%~0 -> 60; <-10% -> 90
    if dev > 0.10:
        return 10
    if dev > 0:
        return 30
    if dev > -0.10:
        return 60
    return 90


def calc_d2_oos(trades_by_date, detail=None):
    """维度2: 滚动样本外检验。按年切分, 取检验年前 5 个有数据年份为调参窗口, 对比检验年胜率。
    返回最近一次 OOS 风险分(样本不足或不适用时 None)。

    2026-12-04 符号修正(依据复核报告 /tmp/research-d2-sign-20261204.md):
    旧式 (te_wr - tr_wr) / tr_wr 正值=检验更好却判高风险, 方向反了; 按设计本意改为
    drop = (tr_wr - te_wr) / tr_wr(正=检验窗口更差=衰减), 阈值映射不变。
    detail: 可选 dict; 成功评估时填入 train_years/test_year/train_n/test_n/train_win/test_win/train_wr/test_wr/drop(审计用)。
    """
    # 回测口径各年 AFG 总体胜率
    year_win = defaultdict(lambda: {"n": 0, "win": 0})
    for d, trades in trades_by_date.items():
        y = d[:4]
        for t in trades:
            if t["mode"] not in AFG_MODES:
                continue
            year_win[y]["n"] += 1
            if _win(t):
                year_win[y]["win"] += 1
    years = sorted(year_win.keys())
    if len(years) < 5:
        return None
    # 用最后一年作为检验窗口, 前5年为调参窗口(近似方案 §3 维度2: 5 年调参 -> 下一年检验)
    # 递归回看每连续 6 年: [y-5..y-1] 调参, y 检验
    def _try_eval(y_train_start, y_test):
        tr, te = year_win.get(y_train_start), year_win.get(y_test)
        # 调参窗口取该年及之后4年聚合? 简化: 用检验年前 5 个含数据的年份聚合
        avail = [yy for yy in years if yy < y_test]
        if len(avail) < 5:
            return None
        train_years = avail[-5:]
        tn = tw = 0
        for yy in train_years:
            tn += year_win[yy]["n"]
            tw += year_win[yy]["win"]
        if tn == 0:
            return None
        tr_wr = tw / tn
        te_wr = te["win"] / te["n"] if te["n"] else None
        if te_wr is None or tr_wr == 0:
            return None
        drop = (tr_wr - te_wr) / tr_wr  # 正=检验窗口更差=衰减; 负=检验更好=好
        if detail is not None:
            detail.update({
                "train_years": train_years, "test_year": y_test,
                "train_n": tn, "test_n": te["n"], "train_win": tw, "test_win": te["win"],
                "train_wr": round(tr_wr, 6), "test_wr": round(te_wr, 6), "drop": round(drop, 6),
            })
        # 衰减率(调参窗口胜率 - 检验窗口胜率)/调参窗口胜率:
        # >20% 高 / 10-20% 关注 / <10% 正常(负值=检验窗口更好=好); 恰 20% 归 60, 恰 10% 归 20。
        if drop > 0.20:
            return 90
        if drop > 0.10:
            return 60
        return 20
    # 取最近一个可评估的检验年
    for y_test in reversed(years):
        if y_test < years[-1]:
            continue
        res = _try_eval(None, y_test)
        if res is not None:
            return res
    return None


def calc_d3_param(trades_by_date):
    """维度3: 参数稳定性。对默认组合做卖出模式微扰(A<->F<->G),
    滚动 60 日收益率相对默认 G 的敏感度。
    某模式收益变化 >30% 或符号翻转 -> 微扰风险。返回 0-100(角度分)。
    """
    # 近 60 日 (60 个有交易的日期)
    all_dates = sorted(trades_by_date.keys())
    recent = all_dates[-60:]
    mode_rets = defaultdict(list)  # mode -> [return_pct]  近60日
    for d in recent:
        for t in trades_by_date[d]:
            if t["mode"] in AFG_MODES:
                mode_rets[t["mode"]].append(t["return_pct"] or 0)
    if OVERFIT_MODE not in mode_rets or len(mode_rets[OVERFIT_MODE]) < 10:
        return None
    def _avg(arr):
        return sum(arr) / len(arr) if arr else 0.0
    base = _avg(mode_rets[OVERFIT_MODE])
    if base == 0:
        return None
    max_sens = 0.0
    for m in AFG_MODES:
        if m == OVERFIT_MODE or not mode_rets.get(m):
            continue
        v = _avg(mode_rets[m])
        sens = abs(v - base) / abs(base)
        # 符号翻转惩罚
        if v * base < 0:
            sens = max(sens, 0.35)
        max_sens = max(max_sens, sens)
    if max_sens > 0.30:
        return 90
    if max_sens > 0.10:
        return 50
    return 20


def calc_quadrant_health(trades_by_date, window=60, prev_health=None):
    """维度4: 象限退化检测(回测口径, 数据充足)。

    对每个象限, 算近 window 个有交易日的胜率 vs 全史胜率(回测预期)。
    近窗口 < 全史-10pp(百分点) -> 该象限退化(degraded=True)。
    退化比例 = 退化的象限数 / 重点象限总数(低样本跳过)。
    同时返回每象限 {last_n_win_rate, backtest_exp(n & 全史胜率), degraded, last_n} 供前端 quadrant_health。
    数据不足(重点象限近窗样本<20)返 None。

    小样本滞回(2026-12-18 任务#396): 近窗样本数 <20(与 degraded 判定门槛同一口径)时, 该象限沿用
    上一次运行的判定(prev_health[q]["degraded"], 持久化落点=上次 OUT_JSON/OUT_EXT_JSON 的
    quadrant_health), 防近窗样本 0↔84 摆动(rating_high 实测)让 d4/综合分 58↔60 跨黄线机制性抖动。
    样本恢复 >=20 后照常重算。沿用标记 degraded_carry=True; 无上次判定(首跑/旧 JSON)保持现状
    (degraded=None, 不进 scored)。last_win_rate/last_n 仍报本次实算值(诚实: 本次确实无样本)。
    阈值 20 内联字面量(与下方 rec_n >= 20 同源), 不引用模块级新名字 —— 保持 ast 抽取式单测
    exec 兼容(test_overfit_assessment_20261107 NAMES 限定)。
    """
    QUADS = ["sig_main", "sig_aux", "sig_special", "sig_backup",
             "mkt_a", "mkt_hk", "mkt_global", "mkt_industry", "mkt_concept",
             "rating_high", "rating_mid", "rating_low",
             "etf_strong", "etf_related", "etf_approx", "etf_has_track"]
    # 各象限: 全史 n/win + 近窗 n/win
    all_dates = sorted(trades_by_date.keys())
    recent_set = set(all_dates[-window:])
    health = {}
    for q in QUADS:
        total_n = total_win = 0
        rec_n = rec_win = 0
        for d, trades in trades_by_date.items():
            in_rec = d in recent_set
            for t in trades:
                if t["quad"] != q or t["mode"] not in AFG_MODES:
                    continue
                hit = _win(t)
                total_n += 1
                total_win += int(hit)
                if in_rec:
                    rec_n += 1
                    rec_win += int(hit)
        if total_n == 0:
            health[q] = {"n": 0, "win_rate": None, "last_n": 0, "last_win_rate": None,
                         "backtest_exp": None, "degraded": None}
            continue
        exp = total_win / total_n * 100
        health[q] = {
            "n": total_n, "win_rate": total_win / total_n * 100,
            "last_n": rec_n, "last_win_rate": (rec_win / rec_n * 100) if rec_n else None,
            "backtest_exp": exp, "degraded": None,
        }
        if rec_n >= 20 and health[q]["last_win_rate"] is not None:
            health[q]["degraded"] = health[q]["last_win_rate"] < exp - 10
        elif rec_n < 20 and prev_health:
            prev_q = prev_health.get(q) if isinstance(prev_health, dict) else None
            if prev_q and prev_q.get("degraded") is not None:
                health[q]["degraded"] = prev_q["degraded"]
                health[q]["degraded_carry"] = True
    return health


def calc_d4_quadrant(trades_by_date, window=60, prev_health=None):
    """维度4得分: 退化比例×100。重点象限这里=所有有数据象限中 degraded 的比例。
    无退化信号返低分; 数据不足返 None。prev_health 透传 calc_quadrant_health 做小样本滞回。"""
    health = calc_quadrant_health(trades_by_date, window, prev_health)
    if not health:
        return None
    scored = [h for h in health.values() if h.get("degraded") is not None and h["n"] >= 20]
    if not scored:
        return None
    degrade_count = sum(1 for h in scored if h["degraded"])
    return round(degrade_count / len(scored) * 100)


# ── 综合风险分 + 等级 ───────────────────────────────────────────────────────
def risk_level(score):
    if not valid_assessment_number(score):
        return "gray"
    if score < 30:
        return "green"
    if score <= 60:
        return "yellow"
    return "red"


def valid_assessment_number(value):
    """0 有效; bool/非数/NaN/Infinity 不构成评估证据, 不设样本数门槛。"""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def compute_risk(d1, d2, d3, d4, as_of=None):
    """完整四维才评综合分; partial_score 是已知维度贡献之和, 不补零冒充完整分。"""
    values = [v if valid_assessment_number(v) else None for v in (d1, d2, d3, d4)]
    weights = (W_D1, W_D2, W_D3, W_D4)
    keys = ["d1", "d2", "d3", "d4"]
    missing = [k for k, v in zip(keys, values) if v is None]
    parts = [w * v if v is not None else None for v, w in zip(values, weights)]
    partial = round(sum(p for p in parts if p is not None))
    return (None if missing else partial), {
        **dict(zip(keys, values)),
        "weighted": {k: round(p, 1) if p is not None else None for k, p in zip(keys, parts)},
        "assessment_status": "complete" if not missing else "unavailable" if len(missing) == 4 else "partial",
        "missing_dims": missing,
        "coverage": round(sum(w for v, w in zip(values, weights) if v is not None), 2),
        "partial_score": partial if len(missing) < 4 else None,
        "as_of": as_of,
    }


def daily_assessment(date, backtest_wr, actual_wr):
    """日点只有双侧有效才可评估; 40 仅为兼容存储值, 不代表有效观测。"""
    backtest_ok, actual_ok = valid_assessment_number(backtest_wr), valid_assessment_number(actual_wr)
    missing = ([] if backtest_ok else ["missing_backtest"]) + ([] if actual_ok else ["missing_actual"])
    return {"assessment_status": "unavailable" if missing else "complete",
            "missing_actual": not actual_ok, "missing_backtest": not backtest_ok,
            "missing_reason": missing, "as_of": date}


def assessed_prev_scores(prev):
    """旧 JSON 没有状态时只凭对应 60 日 raw rolling 证明有效, 不以 40 猜缺项。"""
    rolling = prev.get("accuracy", {}).get("rolling", {})
    def rates(kind):
        rolls = rolling.get(kind, {})
        return {p["date"]: p.get("win_rate") for p in (rolls.get("60") or rolls.get(60, []))}
    bt, act = rates("backtest"), rates("actual")
    scores = []
    for p in prev.get("overfit", {}).get("daily", []):
        status = p.get("assessment_status")
        if status is None:
            status = daily_assessment(p["date"], bt.get(p["date"]), act.get(p["date"]))["assessment_status"]
        flags_ok = (p.get("missing_actual") is False and p.get("missing_backtest") is False) if p.get("assessment_status") else True
        if status == "complete" and flags_ok and valid_assessment_number(p.get("risk_score")):
            scores.append(p["risk_score"])
    return scores


# ── 预警 ─────────────────────────────────────────────────────────────────────
# overfit_high 分级(2026-12-18 用户拍板, 任务#396): 触发条件保持 >=60 不变(判定阈值本身不动),
# 仅告警级别分级 —— 60~73 为 WARN 提醒级(60 分仍是黄区, 机制性抖动 58↔60 不再走 SEVERE 轰炸),
# >=74 为 SEVERE 严重级(真红区照报, 如 10-22 的 74 分)。severe_at 写在规则表内且 _mk_alert 不引用
# 模块级新名字(保持 ast 抽取式单测 exec 兼容, 见 scripts/tests/test_overfit_assessment_20261107.py NAMES)。
ALERT_RULES = {
    "overfit_high": {"level": "WARN", "severe_at": 74,
                     "desc": "综合过拟合风险分 >=60(60~73 提醒级 WARN / >=74 严重级 SEVERE; 60分仍为黄区)"},
    "risk_climbing": {"level": "WARN", "desc": "风险分连续 5 日攀升"},
    "quadrant_degrade": {"level": "WARN", "desc": "重点象限连续 10 日实盘胜率 < 回测预期-15pp"},
    # 触发条件在 evaluate_alerts: d2>=60(衰减率 >10%, 即 >0.10 归 60 档); 文案必须与阈值一致。
    "oos_fail": {"level": "WARN", "desc": "样本外衰减率 >10%"},
    "param_spike": {"level": "WARN", "desc": "卖出模式微扰收益翻转符号或变化>30%"},
}


def evaluate_alerts(risk_score, prev_scores, d1, d2, d3, d4, date):
    """返回 [ {type, level, subject, body} ] 触发的预警。"""
    risk_score, assessment = compute_risk(d1, d2, d3, d4, as_of=date)
    d1, d2, d3, d4 = (assessment[k] for k in ("d1", "d2", "d3", "d4"))
    alerts = []
    if risk_score is not None and risk_score >= 60:
        alerts.append(_mk_alert("overfit_high", risk_score, date, assessment=assessment, d1=d1, d2=d2, d3=d3, d4=d4))

    # 连续 5 日攀升: 取最近 6 个有分日期, 看近 5 次是否严格递增
    if risk_score is not None and len(prev_scores) >= 5:
        recent = prev_scores[-5:]
        if all(recent[i] < recent[i + 1] for i in range(len(recent) - 1)):
            alerts.append(_mk_alert("risk_climbing", risk_score, date, assessment=assessment, prev=recent))

    if d2 is not None and d2 >= 60:
        alerts.append(_mk_alert("oos_fail", risk_score, date, assessment=assessment, d2=d2))
    if d3 is not None and d3 >= 90:
        alerts.append(_mk_alert("param_spike", risk_score, date, assessment=assessment, d3=d3))

    # 象限退化第一版: 数据不充分(实盘象限细分未建), 暂不触发, 预留
    return alerts


def _mk_alert(typ, risk_score, date, **kw):
    rule = ALERT_RULES[typ]
    # 分级(2026-12-18): severe_at 规则在综合分达到该值时升 SEVERE, 否则按规则基础 level(WARN)。
    # 只动告警级别, 不动触发条件(evaluate_alerts 的 >=60 判定保持)。
    level = rule["level"]
    if rule.get("severe_at") is not None and risk_score is not None and risk_score >= rule["severe_at"]:
        level = "SEVERE"
    assessment = kw["assessment"]
    score_label = f"{risk_score}分" if risk_score is not None else "综合风险不可评估"
    subject = f"[过拟合监控] {score_label} · {rule['desc']}"
    score_text = f"<b>{risk_score}</b> / 100" if risk_score is not None else "<b>不可评估</b>"
    missing_text = ", ".join(assessment["missing_dims"]) or "无"
    body = (
        f"<b>过拟合监控预警</b> · 数据日期 {date}<br>"
        f"触发规则: <b>{rule['desc']}</b>(级别 {level})<br>"
        f"当前综合风险分: {score_text}<br>"
        f"评估状态: {assessment['assessment_status']} · 权重覆盖 {assessment['coverage']:.0%} · 缺维: {missing_text}<br>"
        f"数据截至: {assessment['as_of']} · 已知维度贡献(非综合分): {assessment['partial_score']}<br>"
        f"建议: 关注回测参数是否处于历史拟合的尖峰区, 实盘与回测预期若有明显背离, 降低参数依赖/降仓观察。<br>"
    )
    if kw.get("d1") is not None:
        body += f"D1 回测-实盘偏离: {kw['d1']}<br>"
    if kw.get("d2") is not None:
        body += f"D2 样本外衰减: {kw['d2']}<br>"
    if kw.get("d3") is not None:
        body += f"D3 参数稳定: {kw['d3']}<br>"
    return {"type": typ, "level": level, "subject": subject, "body": body,
            "date": date, "risk_score": risk_score,
            **{k: assessment[k] for k in ("assessment_status", "missing_dims", "coverage", "as_of", "partial_score")}}


# ── 邮件发送 ─────────────────────────────────────────────────────────────────
def send_notify(subject, body, level="WARN", dry_run=False, dedup_key=None):
    """调 notify.py 发邮件+Telegram+飞书。dry_run 试发。

    返回 (state, err); state 三态(**判据 = `notify_state` 解析 notify.py 输出, 不看 rc**):
      · "sent"       = 真发出/真入队;
      · "suppressed" = 命中 notify.py 的 dedup 抑制行(`[notify][dedup] suppress key=...`)⇒
                       **成功且已知**(窗口内已发过, 本轮不重发), 不是发送失败;
      · "failed"     = 全渠道失败 / 未知形态 / 子进程异常。
    历史病灶(#241 同族 + 2026-11-11 RCA): notify.py main() 恒 return 0 ⇒ 不能看 rc; 旧实现用
    二值 `notify_sent`, 把 dedup 抑制当 False, 调用方再打成「发送失败」并写 notify_error, 线上
    数据产物误报。现改用 `notify_state` 三态, 由调用方区分抑制(不写 notify_error)。
    fail-safe: 判不出 ⇒ "failed"(下轮重试, 不吞真故障)。
    """
    notify = os.path.join(SCRIPT_DIR, "notify.py")
    cmd = [sys.executable, notify, subject, body]
    if level == "SEVERE":
        cmd.append("--severe")
    if dedup_key:
        # 窗口 = 23h(见 NOTIFY_DEDUP_WINDOW_SECS 注释: 24h 会因每日定时晚 55-75s 触发隔天一发)
        cmd += ["--dedup-key", dedup_key, "--dedup-window", str(NOTIFY_DEDUP_WINDOW_SECS)]
    if dry_run:
        cmd.append("--dry-run")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        out = (r.stdout or "") + (r.stderr or "")
        return notify_state(out), r.stderr
    except Exception as e:  # noqa: BLE001
        return "failed", str(e)


def deliver_alerts(alerts, dry_run=False):
    """给每条预警发通知, 并回写 `sent` / `notify_state` / `notify_error`(dry-run 不发)。

    字段语义(2026-11-11 RCA 三态改造):
      · `sent`         = **真实发出**才算 True(suppressed/failed 均为 False), 保持既有观测字段语义;
      · `notify_state` = "sent" / "suppressed" / "failed"(dry-run 时 "dry_run", 非发送尝试);
      · `notify_error` = 仅 "failed" 非空; **"suppressed" 是成功且已知(窗口内已发过), 不得写错误**。
    独立成函数 = 三态写回语义的唯一实现点, 便于单测直接喂替身 subprocess。
    """
    for a in alerts:
        print(f"   ⚠ 触发预警: {a['type']} ({a['level']})")
    if dry_run:
        for a in alerts:
            a["sent"] = False
            a["notify_state"] = "dry_run"
            a["notify_error"] = "dry_run"
        return alerts
    # SEVERE 优先发; warn 也发(不轰炸: 同类型 23h dedup, 见 NOTIFY_DEDUP_WINDOW_SECS)
    # 键带级别后缀(2026-12-18): WARN 已发后次日升到 SEVERE(如 60→74)必须重新发出, 不能被同键
    # 23h 窗口吞掉真红区(降噪铁律: 降级只动级别, 升级照报)。降级方向(SEVERE→WARN 回落): SEVERE 日
    # 只给 _severe 键落窗, WARN 键当日无记录, 次日回落到 60-73 时 WARN 键视同首报、照发一条回落
    # 提醒; 仅 WARN→WARN 在 23h 窗内(如同日重跑)才被抑制(不重报)。SEVERE 键需同步登记:
    # scripts/alert_noise_count.py OVERFIT_MODEL_KEYS(业务人群精确匹配, §22 登记点)。
    for a in alerts:
        dedup = "overfit_" + a["type"] + ("_severe" if a["level"] == "SEVERE" else "")
        state, err = send_notify(a["subject"], a["body"], a["level"],
                                 dry_run=dry_run, dedup_key=dedup)
        a["sent"] = state == "sent"
        a["notify_state"] = state
        a["notify_error"] = err if state == "failed" else None
        if state == "suppressed":
            print(f"   {a['type']}: 窗口内抑制(成功且已知, 本轮不重发)")
        elif state == "sent":
            print(f"   {a['type']}: 发送成功")
        else:
            print(f"   {a['type']}: 发送失败 {(err or '').strip()[-200:]}")
    return alerts


# ── 主流程 ───────────────────────────────────────────────────────────────────
def _load_json_if_exists(path):
    """读 JSON 产物, 缺失/损坏返 {}(滞回/历史序列消费方按『无上次记录』降级, 不阻断打点)。"""
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def load_prev_state():
    return _load_json_if_exists(OUT_JSON)


def load_prev_ext_state():
    """上次 ext 产物(K档/MA3 bank)。象限小样本滞回(2026-12-18)各 bank 口径各自沿用
    自己的上次判定(§22: 不拿 raw 的判定给 K档用), 故 ext 侧单独一份。"""
    return _load_json_if_exists(OUT_EXT_JSON)


def _derive_daily_series(bt_roll, act_roll, current_risk, latest_date, win=60, min_n=20):
    """从「实盘 vs 回测 W 日滚动胜率偏离」派生历史每日过拟合风险分序列(无前视)。
    注意: 本函数消费 rolling_win_rates 已算好的序列, 内部无 flat n<min_n 判断(样本数下限已去掉,
    min_n 参数仅为透传占位)。

    设计(公示): 过拟合监控核心 = 「回测预期好但实盘表现差」的偏离信号。
    对每个历史日 T, 用截至 T 的实盘 __win__ 日滚动胜率 vs 回测 __win__ 日滚动胜率偏离(pp) 映射风险分:
      dev = 实盘胜率 - 回测胜率(百分点)
      dev > +10pp  -> 低风险(实盘超预期, 10-25)
      0 ~ +10pp    -> 正常(25-45)
      -10pp ~ 0    -> 关注(50-65)
      dev < -10pp  -> 高风险(实盘显著低于回测预期, 70-95)
    返回 [{date, risk_score, level, win_rate(回测%), assessment_status,
          missing_actual, missing_backtest, missing_reason, as_of}], 供前端 daily 曲线。
    缺实盘保留40的存储数值, assessment_status=unavailable; 消费者须按状态排除观测。

    2026-09-30 #144 根因修复(用户拍板口径, §23.7 已放行):
      驱动日期从「仅回测日期」改为「回测 ∪ 实盘 日期并集」。原实现只遍历回测侧日期
      (btw), 实盘侧仅查表, 导致「有实盘、但该日无回测样本」的交易日整条不产出记录
      (风险线末点停在 09-21, 而实盘侧已有到 09-28 的数据)。
      并集口径: 回测有、实盘缺 -> 保持老口径(中性 40, 冻结不动);
      实盘有、回测缺(本次新增) -> 缺失侧留空(win_rate=null / risk_score=null /
      level=null), 不填 40 或任何中性值 —— 无回测对照=算不出偏离, 填中性=凭空断言
      「正常」=造假信号(参照 L44 has_track 口径漂移红线)。日期并集后按 8 位
      YYYYMMDD 字符串升序排序(等价时间序, 两侧同格式实测一致)。
    """
    seq = []
    btw = bt_roll.get(win, []) or bt_roll.get(str(win), [])
    actw = {}
    for p in (act_roll.get(win, []) or act_roll.get(str(win), [])):
        actw[p["date"]] = p.get("win_rate")
    # #144: 回测侧完全没有数据(如 sell/sell_stop_loss 无回测对照) -> 保持空序列,
    # 前端走「无回测对照, 风险分不适用」提示, 不产出全 null 点制造空白卡。
    if not btw:
        return seq
    btw_map = {}
    for p in btw:
        wr_pct = p.get("win_rate")   # 回测百分比(42.92)
        if not valid_assessment_number(wr_pct):
            continue
        btw_map[p["date"]] = wr_pct
    for d in sorted(set(btw_map) | set(actw)):
        b_wr = btw_map.get(d)
        if b_wr is None:
            # 实盘有、回测缺(本次新增类): 缺失侧留空, 不做中性断言
            seq.append({"date": d, "risk_score": None, "level": None, "win_rate": None,
                        **daily_assessment(d, b_wr, actw.get(d))})
            continue
        a_wr = actw.get(d)
        if not valid_assessment_number(a_wr):
            # 实盘缺失(该日无 index 收盘等) -> 中性 40(老口径, 冻结)
            sc = 40.0
        else:
            dev = a_wr - b_wr  # 百分点
            if dev > 10:
                sc = max(10, 25 - (dev - 10) * 0.5)   # 实盘超预期越多风险越低
            elif dev > 0:
                sc = 35 - dev * 1.0                    # 0~10pp -> 25-35
            elif dev > -10:
                sc = 55 - dev * 1.0                    # 0~-10pp -> 55-65
            else:
                sc = min(95, 70 - (dev + 10) * 1.5)   # <-10pp -> 70-95 高风险
        sc = max(0, min(100, sc))
        seq.append({"date": d, "risk_score": round(sc),
                    "level": risk_level(sc),
                    "win_rate": round(b_wr, 1),
                    **daily_assessment(d, b_wr, a_wr)})
    return seq


def derive_daily_for_rolls(bt_roll, act_roll, latest_date, min_n=20):
    """对单维度 bt/act 滚动序列, 派生 WINDOWS(10/15/30/60/100)多套 daily(统计口径可切)。
    样本数下限判定随 rolling_win_rates(2026-08-17 已完全去掉), 本函数仅透传 min_n 占位。"""
    return {
        str(w): _derive_daily_series(bt_roll, act_roll, None, latest_date, win=w, min_n=min_n)
        for w in WINDOWS
    }


def _compute_bank(by_date, close_map, trades_by_date, grade_map, latest_signal, ts_map=None,
                 prev_health=None):
    """由（已可选过滤的）原始样本计算 accuracy + overfit 两棵子树。
    被 build_output 调用多次：未过滤(raw) + 过滤(filtered, AI宏删线层) + by_k(全信号top-K 4套) + filtered_by_k(降亏过滤后top-K 4套)。
    D2/D3/D4/象限用过滤后的 trades_by_date(保持一致, 见 §5.1/§5.4)。
    2026-08-16 窗口语义改造v2: 统计口径可切 10/15/30/60/100(默认60), 输出多套滚动序列;
    前端「显示范围」只截取最近 N 日展示(30/60/90/180), 不改变统计窗口。
    2026-08-17 方案A: ts_map={index_id: track_score|None}(board_etf_map) 传入 bucket_actual, 实盘线限定回测宇宙。"""
    # 滚动按全部候选口径各算一套(10/15/30/60/100); accuracy.rolling/daily_by_win/daily_by_dim 均多套
    _ROLL_WIN = WINDOWS
    bt_daily = bucket_backtest_trades(trades_by_date, None)
    bt_dates = sorted(bt_daily.keys())
    actual_daily = bucket_actual(by_date, close_map, latest_signal, grade_map, universe=ts_map) if by_date else []

    # 滚动窗口(total 维度)
    bt_points = [{"date": d, **bt_daily[d]} for d in bt_dates]
    actual_dates = [p["date"] for p in actual_daily]
    act_points = [{"date": p["date"], **{k: v for k, v in p.items() if k in ("total", "by_signal", "by_grade")}} for p in actual_daily]
    bt_roll = rolling_win_rates(bt_points, bt_dates, _ROLL_WIN)
    act_roll = rolling_win_rates(act_points, actual_dates, _ROLL_WIN)

    def _trim_roll(roll):
        return {str(w): seq[-SURFACE_DAYS:] for w, seq in roll.items()}

    grade_sig_keys_map = {
        "high": ["by_grade", "high"], "mid": ["by_grade", "mid"], "low": ["by_grade", "low"],
    }
    by_grade_out = {}
    for g in ("high", "mid", "low"):
        kp = grade_sig_keys_map[g]
        bt_r = rolling_win_rates(bt_points, bt_dates, _ROLL_WIN, key_path=kp)
        act_r = rolling_win_rates(act_points, [p["date"] for p in actual_daily], _ROLL_WIN, key_path=kp)
        by_grade_out[g] = {"backtest": _trim_roll(bt_r), "actual": _trim_roll(act_r)}

    sig_map_bt = {
        "buy": ["by_signal", "buy"], "buy_aux": ["by_signal", "buy_aux"],
        "buy_special": ["by_signal", "buy_special"], "buy_backup": ["by_signal", "buy_backup"],
    }
    sig_map_act = dict(sig_map_bt)
    sig_map_act.update({
        "sell": ["by_signal", "sell"], "sell_stop_loss": ["by_signal", "sell_stop_loss"],
    })
    by_signal_out = {}
    for sig in ("buy", "buy_aux", "buy_special", "buy_backup", "sell", "sell_stop_loss"):
        entry = {}
        if sig in sig_map_bt:
            bt_r = rolling_win_rates(bt_points, bt_dates, _ROLL_WIN, key_path=sig_map_bt[sig])
            entry["backtest"] = _trim_roll(bt_r)
        else:
            entry["backtest"] = {}
        if sig in sig_map_act:
            act_r = rolling_win_rates(act_points, [p["date"] for p in actual_daily], _ROLL_WIN, key_path=sig_map_act[sig])
            entry["actual"] = _trim_roll(act_r)
        else:
            entry["actual"] = {}
        by_signal_out[sig] = entry

    # 4 维过拟合。后端 current(卡片不显示)固定 60 窗口口径=单一权威值(前端不自算 §23.6,
    # D2/D3/D4 不随窗口, 仅 D1 窗口相关; 前端切换统计口径时仅曲线(daily_by_win/daily_by_dim)随口径重算,
    # current 综合分保持 60。缺维不可评估, partial_score 单列; 公示见前端帮助及设计 §8)
    d1 = calc_d1_deviation(act_roll.get(60, []), bt_roll.get(60, []), 60)
    d2_detail = {}
    d2 = calc_d2_oos(trades_by_date, detail=d2_detail)
    d3 = calc_d3_param(trades_by_date)
    quadrant_health = calc_quadrant_health(trades_by_date, 60, prev_health)
    d4 = calc_d4_quadrant(trades_by_date, 60, prev_health)
    risk, risk_detail = compute_risk(d1, d2, d3, d4, as_of=latest_signal)

    out = {
        "accuracy": {
            "backtest_daily": {d: {"n": bt_daily[d]["total"]["n"], "win": bt_daily[d]["total"]["win"],
                                   "win_rate": bt_daily[d]["total"]["win_rate"]} for d in bt_dates[-SURFACE_DAYS:]},
            "actual_daily": [{"date": p["date"], "n": p["total"]["n"], "win": p["total"]["win"],
                              "win_rate": p["total"]["win_rate"]}
                             for p in actual_daily if p.get("date") <= latest_signal][-SURFACE_DAYS:],
            "rolling": {
                "backtest": {str(w): roll[-SURFACE_DAYS:] for w, roll in bt_roll.items()},
                "actual": {str(w): roll[-SURFACE_DAYS:] for w, roll in act_roll.items()},
                "by_signal": {
                    sig: {"backtest": by_signal_out[sig]["backtest"], "actual": by_signal_out[sig]["actual"]}
                    for sig in ("buy", "buy_aux", "buy_special", "buy_backup", "sell", "sell_stop_loss")
                },
                "by_grade": {
                    g: {"backtest": by_grade_out[g]["backtest"], "actual": by_grade_out[g]["actual"]}
                    for g in ("high", "mid", "low")
                },
            },
        },
        "overfit": {
            "current": {
                "date": latest_signal,
                "risk_score": risk, "level": risk_level(risk),
                **risk_detail,
                # D2 审计明细(train/test 胜率与衰减率); 样本不足无评估时不出现该键
                **({"d2_detail": d2_detail} if d2_detail else {}),
            },
            "daily": _derive_daily_series(bt_roll, act_roll, risk, latest_signal, win=60)[-SURFACE_DAYS:],
            "daily_by_win": {
                # 统计口径多套(10/15/30/60/100), 前端按选中口径换 key 读取 → 两图随口径重算
                str(w): _derive_daily_series(bt_roll, act_roll, risk, latest_signal, win=w)[-SURFACE_DAYS:]
                for w in WINDOWS
            },
            "daily_by_dim": {
                "grade": {
                    g: {
                        str(w): _derive_daily_series(
                            by_grade_out[g]["backtest"], by_grade_out[g]["actual"],
                            risk, latest_signal, win=w)[-SURFACE_DAYS:]
                        for w in WINDOWS
                    }
                    for g in ("high", "mid", "low")
                },
                "sig_type": {
                    sig: {
                        str(w): _derive_daily_series(
                            by_signal_out[sig]["backtest"], by_signal_out[sig]["actual"],
                            risk, latest_signal, win=w)[-SURFACE_DAYS:]
                        for w in WINDOWS
                    }
                    for sig in ("buy", "buy_aux", "buy_special", "buy_backup", "sell", "sell_stop_loss")
                },
            },
            "quadrant_health": quadrant_health,
        },
    }
    return out


# ── R2 上传外层超时 + 梯度守卫(#223④, 对齐 #217② 先例)─────────────────────────
# 三层梯度(逐层实测锚定, 见 docs/ops/223-overfit-monitor-timeout-20261006.md):
#   L0 内层 = 发布子进程强制单请求30s + 锁后工作预算；其它调用方的云.env仍为600s
#   L1 本层 = 对受控发布worker的 subprocess 超时(_R2_UPLOAD_TIMEOUT, #223④ 由 180 抬到 900;
#      2026-12-03 抬到 1500 —— 12-02 受保护版本备份 676.8s + 主发布 88s 已撞 779s 工作预算,
#      gzip 改造后主/ext 发布仅 2.1MB 但备份仍是明文 23.7MB, 余量只剩 50–180s, 抬到 1500 留余量)
#   L2 外层 = systemd TimeoutStartSec(trade-overfit-monitor.service, 2026-10-31 起 **1920s**;
#      旧值 360s 与本层 900+60 倒置, 每天打「本层 R2 上传超时 900s >= 外层 systemd 墙 360s」告警,
#      见台账 L55 / #364 同类全仓审计。1500+60 仍 < 1920-300 余量 ⇒ 梯度成立)
# 判据(优雅 vs 激进): L1 超时后被 except subprocess.TimeoutExpired 捕获 → 打 ✗ R2_UPLOAD_TIMEOUT
#   标记(优雅); L2 = systemd SIGKILL, 进程内无任何捕获(激进)。正确梯度 = 激进必须更慢 ⇒ L1 < L2;
#   L2 = 0(无界)时无上界约束, 放行(不生硬比较)。另守 #217② 先例: L1 > L0 —— 否则本层在 upload_r2
#   自身 HTTP 超时前就杀子进程, 丢了子进程诊断输出与 --skip-if-locked 等锁重试窗口。
# ⚠ L2 探测不可信时一律**视为无界**(2026-10-07 修, CI 红事故): `systemctl show` 对**不存在的 unit**
#   不报错, 而是回填编译默认 TimeoutStartUSec='1min 30s'(=90s, exit 0; systemd#40046)⇒ 直接采信的话,
#   unit 改名 / 未 daemon-reload / systemd 未就绪时守卫会把 L1 从 1500 **静默**塌到 `max(90-300,1)=1`s
#   (1s 的 R2 上传必被杀, 比"无界"危险得多)。故探测须同时校验 LoadState == 'loaded'。
_R2_UPLOAD_TIMEOUT = 1500
_R2_UPLOAD_TIMEOUT_MARGIN = 300
_OVERFIT_SYSTEMD_UNIT = "trade-overfit-monitor.service"

# systemd 时间跨度单位 → 秒(TimeoutStartUSec 输出形如 'infinity'/'10min'/'1h 30min'/'600s')
_SYSTEMD_SPAN_UNITS = {
    "us": 1e-6, "usec": 1e-6, "µs": 1e-6,
    "ms": 1e-3, "msec": 1e-3,
    "s": 1.0, "sec": 1.0, "second": 1.0, "seconds": 1.0,
    "m": 60.0, "min": 60.0, "minute": 60.0, "minutes": 60.0,
    "h": 3600.0, "hr": 3600.0, "hour": 3600.0, "hours": 3600.0,
    "d": 86400.0, "day": 86400.0, "days": 86400.0,
    "w": 604800.0,
}


def _parse_systemd_span_secs(value):
    """systemd 时间跨度(如 '10min'/'1h 30min'/'600s'/'infinity')→ 秒; 无法解析 → 0。"""
    v = (value or "").strip()
    if not v or v == "infinity":
        return 0
    total, matched = 0.0, False
    for num, unit in re.findall(r"(\d+(?:\.\d+)?)\s*([a-zµ]+)?", v):
        mul = _SYSTEMD_SPAN_UNITS.get((unit or "s").lower())
        if mul is None:
            return 0
        total += float(num) * mul
        matched = True
    return int(total) if matched else 0


def _systemd_outer_wall_secs(unit=_OVERFIT_SYSTEMD_UNIT):
    """外层 systemd TimeoutStartSec(秒)。0 / 'infinity' / **探测不可信** 一律 = 无上界(放行 base)。

    ⚠ 为什么必须查 LoadState(2026-10-07 CI 红事故根治, §23.2 根因修复):
    `systemctl show` 对**不存在的 unit** 既不报错也不返回空, 而是回填编译期默认值
    (TimeoutStartUSec='1min 30s'=90s, exit 0;systemd/systemd#40046)。若只 `--value` 取
    TimeoutStartUSec, 则 unit 改名 / 尚未 daemon-reload / systemd 未就绪 / 非生产机(GitHub
    Actions runner 有 systemd 但无本 unit)时, 都会拿到 90s 这个**假墙** ⇒ 守卫把本层预算从 1500
    静默塌到 `max(90-300,1)=1`s ⇒ R2 上传 1s 即被杀。故**同一次 show 里取 LoadState**, 只有
    'loaded' 才采信 TimeoutStartUSec;缺失 / not-found / error / masked ⇒ 视为探测失败 ⇒ 0
    (与 outer_wall_secs=0 同路, 放行 base 1500, 绝不塌到 1s)。
    实现形态对齐同根因先例 `gen_schedule_stats.py:_systemd_last_exit`(2026-09-22 同款治误报:
    带属性名前缀 key=value 免 `--value` 输出顺序依赖 + returncode≠0 视为读不到 ⇒ 不猜)。
    另: 无 systemctl(mac) / 权限不足 / 超时 ⇒ subprocess 抛异常 ⇒ 同样 0。
    """
    try:
        r = subprocess.run(
            ["systemctl", "show", unit, "-p", "LoadState", "-p", "TimeoutStartUSec"],
            capture_output=True, text=True, timeout=5)
    except Exception:  # noqa: BLE001  (mac 无 systemctl / 只读探测失败 → 视为无界)
        return 0
    if r.returncode != 0:      # 命令本身失败 ⇒ 输出不可信, 不猜
        return 0
    props = {}
    for line in (r.stdout or "").splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            props[k.strip()] = v.strip()
    if props.get("LoadState") != "loaded":
        return 0               # unit 不存在(回填默认值)/未加载 ⇒ 不采信假墙
    return _parse_systemd_span_secs(props.get("TimeoutStartUSec", ""))


def _r2_upload_timeout(outer_wall_secs=None):
    """本层 subprocess 超时预算(秒), 带运行时梯度守卫(#223④, 对齐 #217② 先例)。

    - 外层 systemd(L2)> 0 且本层 ≥ 外层 ⇒ 倒置(systemd 硬杀会抢在本层优雅超时之前) ⇒
      自动收到「外层 - 余量」并 warn;
    - 外层 = 0(无界)⇒ 无上界约束, 放行本层预算(不生硬比较);
    - 内层 R2 HTTP(L0)≥ 本层 ⇒ 倒置/零梯度(本层在 upload_r2 自身 HTTP 超时前杀子进程) ⇒
      自动抬到「内层 + 余量」并 warn。
    """
    outer = _systemd_outer_wall_secs() if outer_wall_secs is None else int(outer_wall_secs)
    base = _R2_UPLOAD_TIMEOUT
    if outer > 0 and base >= outer:
        want = max(outer - _R2_UPLOAD_TIMEOUT_MARGIN, 1)
        print(f"⚠ [overfit-monitor] 本层 R2 上传超时 {base}s >= 外层 systemd 墙 {outer}s"
              f"(梯度倒置/零梯度: systemd 硬杀会抢在优雅超时之前), 自动收到 {want}s"
              f"(外层-{_R2_UPLOAD_TIMEOUT_MARGIN}s 余量)", flush=True)
        base = want
    try:
        http_to = int(os.environ.get("R2_UPLOAD_HTTP_TIMEOUT") or "30")
    except (TypeError, ValueError):
        http_to = 30
    if base <= http_to:
        if outer > 0 and http_to + _R2_UPLOAD_TIMEOUT_MARGIN >= outer:
            print(f"⚠ [overfit-monitor] 内层 HTTP 超时 {http_to}s 与外层 systemd 墙 {outer}s 无法同时"
                  f"满足梯度(本层保 {base}s, 外层优先不越墙)", flush=True)
        else:
            want = http_to + _R2_UPLOAD_TIMEOUT_MARGIN
            print(f"⚠ [overfit-monitor] 本层 R2 上传超时 {base}s <= 内层 HTTP 超时 {http_to}s"
                  f"(梯度倒置/零梯度), 自动抬到 {want}s(内层+{_R2_UPLOAD_TIMEOUT_MARGIN}s 余量)",
                  flush=True)
            base = want
    return base


def _bind_publication_pair(main, ext):
    """One computation's identity, independent of the minute display timestamp."""
    import uuid
    token = uuid.uuid4().hex
    main['publication_run_id'] = ext['publication_run_id'] = token


def build_output(rebuild=False, dry_run=False):
    # 写/上传路径守卫(惰性求值, 方案 A 2026-09-30): import 不再触发(曾致 import 即 SystemExit
    # + 假告警); 真正写盘/上传前先校验部署源树, 误写 git 仓仍拦截 + 告警(防再犯机制 E, §23.11
    # 不静默)。REPO 已在模块顶层由 pick_repo() 惰性解析; 守卫只校验不动值(合法分支返回同一 repo,
    # 非法分支 raise SystemExit, 无「改值后放行」路径), 返回值无需收。
    guard_deploy_source_tree(REPO)
    conn_ok = True
    try:
        conn = sqlite3.connect(find_db())
        conn.row_factory = sqlite3.Row
    except Exception as e:  # noqa: BLE001
        print(f"⚠ DB 连接失败: {e}", file=sys.stderr)
        conn_ok = False
        conn = None

    if conn_ok:
        by_date_raw = load_signal_daily(conn)
        close_map = load_index_close(conn)
    else:
        by_date_raw, close_map = {}, {}
    trades_by_date_raw, trades_generated = load_trades()
    market_map = load_market_map()

    latest_signal = max(by_date_raw.keys()) if by_date_raw else "0"

    # 实盘评级(与回测同源阈值 0.75/0.55, 当前10d.score 分档)
    grade_map = load_signal_grade_map()

    # AI 宏过滤上下文(board_etf_map track_score + hs300 MA60 bull + market_map)
    ctx = FilterCtx(market_map,
                    ts_map=load_board_etf_track_score(),
                    bull_state=build_market_state_hs300(close_map),
                    tier_map=load_board_etf_track_tier())

    # 上次产物(象限小样本滞回输入, 2026-12-18): 各 bank 口径读回**自己**上次写的
    # quadrant_health(主文件 raw/filtered; ext 文件 K档/MA3), §22 口径隔离不互用。
    prev = load_prev_state()
    prev_ext = load_prev_ext_state()

    def _prev_quad(bank, *bank_path):
        """取某 bank 上次 quadrant_health; bank_path 为 ext 文件内的子键路径(by_k, k 等)。"""
        node = bank
        for key in bank_path:
            if not isinstance(node, dict):
                return None
            node = node.get(key)
        if not isinstance(node, dict):
            return None
        overfit = node.get("overfit")
        return overfit.get("quadrant_health") if isinstance(overfit, dict) else None

    # 两棵 bank: 未过滤(现状) + 过滤(AI宏删线层) —— 前端「AI降亏过滤」开关切换读取
    bank_raw = _compute_bank(by_date_raw, close_map, trades_by_date_raw, grade_map, latest_signal,
                             ts_map=ctx.ts_map, prev_health=_prev_quad(prev))
    if conn_ok:
        by_date_filt = filter_actual_by_date(by_date_raw, ctx, grade_map)
    else:
        by_date_filt = {}
    trades_by_date_filt = filter_trades_by_date(trades_by_date_raw, ctx, mode_filt=AFG_MODES)
    bank_filt = _compute_bank(by_date_filt, close_map, trades_by_date_filt, grade_map, latest_signal,
                              ts_map=ctx.ts_map, prev_health=_prev_quad(prev, "filtered"))

    # MA3连3日 bank(2026-12-03 监控卡开关): 与 filtered 同构, 独立一份; 只剔成交 ma3=="hit"
    # (miss/na 保留, 与首页/lab post 口径逐字一致)。落 ext 文件(懒加载)而非主文件:
    # 实测该 bank 与 filtered 同构 ~2.4MB, 放主文件会让默认首屏载荷 +40%; ext 只在 K/MA3 交互时拉取。
    trades_by_date_ma3 = filter_trades_by_ma3(trades_by_date_raw, mode_filt=AFG_MODES)
    ma3_status_index = build_ma3_status_index(trades_by_date_raw)
    by_date_ma3 = filter_actual_by_ma3(by_date_raw, ma3_status_index) if conn_ok else {}
    bank_ma3 = _compute_bank(by_date_ma3, close_map, trades_by_date_ma3, grade_map, latest_signal,
                             ts_map=ctx.ts_map, prev_health=_prev_quad(prev_ext, "ma3"))

    # K 档(2026-08-16): K 档 × 降亏开关两开关独立(用户拍板修正) —— 前端:
    #   降亏开 + K 档 = filtered_by_k[k](降亏过滤人口 top-K); 降亏关 + K 档 = by_k[k](全信号人口 top-K)。
    #   by_k 与 filtered_by_k 各有 K=1..4 一套, 共 8 套; K 独立可用不依赖降亏开关(与首页/Lab 语义对齐 §23.6)。
    K_ALLOWED = [1, 2, 3, 4]
    by_k = {}
    filtered_by_k = {}
    for k in K_ALLOWED:
        # 全信号人口 top-K(降亏关): 由原始 by_date_raw 选 top-K
        kept_raw = build_topk_kept_map(by_date_raw, ctx, grade_map, k)
        by_date_raw_k = filter_by_date_by_kept(by_date_raw, kept_raw) if conn_ok else {}
        trades_raw_k = filter_trades_by_kept(trades_by_date_raw, kept_raw)
        by_k[str(k)] = _compute_bank(by_date_raw_k, close_map, trades_raw_k, grade_map, latest_signal,
                                     ts_map=ctx.ts_map, prev_health=_prev_quad(prev_ext, "by_k", str(k)))
        # 降亏过滤人口 top-K(降亏开): 由过滤后 by_date_filt 选 top-K
        kept_filt = build_topk_kept_map(by_date_filt, ctx, grade_map, k)
        by_date_filt_k = filter_by_date_by_kept(by_date_filt, kept_filt)
        trades_filt_k = filter_trades_by_kept(trades_by_date_filt, kept_filt)
        filtered_by_k[str(k)] = _compute_bank(by_date_filt_k, close_map, trades_filt_k, grade_map, latest_signal,
                                              ts_map=ctx.ts_map, prev_health=_prev_quad(prev_ext, "filtered_by_k", str(k)))

    # 预警主口径 = 未过滤的风险分(现状行为不变); filtered 仅作前端对比数据
    d1 = bank_raw["overfit"]["current"]["d1"]
    d2 = bank_raw["overfit"]["current"]["d2"]
    d3 = bank_raw["overfit"]["current"]["d3"]
    d4 = bank_raw["overfit"]["current"]["d4"]
    risk = bank_raw["overfit"]["current"]["risk_score"]

    # prev/prev_ext 已在象限滞回段加载(见 _prev_quad); 此处只派生历史序列。
    prev_scores = assessed_prev_scores(prev)
    alerts = evaluate_alerts(risk, prev_scores, d1, d2, d3, d4, latest_signal)

    # 构造输出
    out = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "version": "v4",  # v4 (2026-12-18): overfit_high 告警分级(60~73 WARN / >=74 SEVERE, 触发仍>=60) + 象限小样本滞回(quadrant_health 新增 degraded_carry 键)
        # v3 (2026-12-04): D2 衰减公式修正为 (调参胜率-检验胜率)/调参胜率 + current.d2_detail 审计字段
        "config": {
            "default_k": DEFAULT_K, "modes": AFG_MODES, "overfit_mode": OVERFIT_MODE,
            "windows": WINDOWS, "weights": {"d1": W_D1, "d2": W_D2, "d3": W_D3, "d4": W_D4},
            "data_sources": {
                "backtest": "signal_kelly_trades.json", "actual": "signal_daily+index_daily",
                "trades_generated_at": trades_generated,
                "signal_daily_max_date": latest_signal,
            },
            "ai_filter": {
                "version": "v1.1.0",
                "rule_count": 9,
                "desc": "AI宏删线层: 8键(基础5+核心3)+1类(未入样本 _bt_in_universe)。开关开启时监控只统计未命中删线的信号。",
            },
            "topk": {
                "desc": "K档 × 降亏开关两开关独立(2026-08-16): by_k=全信号人口top-K, filtered_by_k=降亏过滤人口top-K(降亏开用)。排序口径=track_score DESC→评级→信号类型, 与首页AI建议top-K同源(§23.6)。K独立可用不依赖降亏开关。",
                "k_allowed": [1, 2, 3, 4],
            },
            "ma3_filter": {
                "desc": "MA3连3日降亏过滤(2026-12-03, 默认关): 只剔除成交 MA3 状态=hit 的样本(miss/na/空保留), "
                        "与首页 tds_home_ma3/凯利 lab post 口径逐字一致(post=先选样再剔除、不补位)。"
                        "回测侧取 signal_kelly_trades.json 第 28 列 ma3(单一事实源 app/ma3.py, 前端不重算); "
                        "实盘侧按同(信号日+标的+信号类型)回测成交的冻结 ma3 打标, 无对应成交=不可判保留。"
                        "开关关闭时读原有 bank, 数字逐位不变。数据落 overfit_monitor_ext.json 的 ma3 键(懒加载)。",
                "rule": "hit 剔除 / miss·na·空 保留",
                "source": "signal_kelly_trades.json.ma3 (TRADE_FIELDS[27])",
                "bank_location": "overfit_monitor_ext.json#ma3",
            },
            "recent": {
                "desc": "T3-2(2026-08-23) 近N日逐信号明细(每键命中标注+回测A/F/G胜负+实盘胜负), 供监控卡7模式下拉前端组集。键命中=v1.1.2四档口径(与首页/凯利同源); 老filtered bank仍为MA60口径(历史遗留待用户拍板)。信号级子集: price_bin/ETF相关性组件不可判降级跳过。",
                "days": RECENT_DAYS,
                "tier_codes": {"0": "非A股类/无数据", "1": "牛市·主升", "2": "上升期", "3": "下降期", "4": "熊市·主跌"},
            },
        },
    }
    out["accuracy"] = bank_raw["accuracy"]
    out["overfit"] = bank_raw["overfit"]
    # 修复(2026-08-24, 用户拍板): B拆分 commit 70163b663 误删主文件 filtered 挂载——拆分前
    # L1643 本为 out["filtered"] = bank_filt, 注释声明「filtered 留主文件」却无赋值, 致
    # 「降亏开+无K档」默认路径(app.js _ovFade)读到全信号人口而非过滤人口(check_overfit_split_parity
    # L101 断言 main 含 filtered 当时未挂自动链故未拦)。现恢复同构挂载(bank_filt 整体, 与拆分前一致),
    # parity 校验同批挂 deploy.sh 1.2.2 + overfit_monitor.sh 打点链防再犯。
    out["filtered"] = bank_filt
    # B拆分(2026-08-24): by_k/filtered_by_k 不再挂主文件, 单独落 OUT_EXT_JSON(K档交互专用,
    # 默认首屏零消费); filtered 留主文件——它是「降亏开+无K档」默认路径 bank(app.js _ovBank
    # L2204, 调研报告 §2.4 实测), 拆走会致老数据过渡期/组集回退场景首屏多一次拉取。
    ext_out = {
        "generated_at": out["generated_at"],
        "version": out["version"],
        "desc": "扩展bank: K档(by_k=全信号人口top-K / filtered_by_k=降亏过滤人口top-K) + "
                "MA3连3日过滤bank(ma3, 2026-12-03), 与主文件 overfit_monitor.json 同一次打点产出"
                "(generated_at 对齐); 仅前端 K档×{p8对照/组集失败/降亏关} 或开启「MA3连3日」开关时按需拉取。"
                "拆分前数值逐位一致校验: scripts/check_overfit_split_parity.py",
        "by_k": by_k,
        "filtered_by_k": filtered_by_k,
        "ma3": bank_ma3,
    }

    # T3-2(2026-08-23) recent 明细块: 近 RECENT_DAYS 日逐信号打点(每键命中+回测/实盘胜负),
    # 供前端监控卡 7 模式下拉组集(键命中是后端打的标记; 前端只组集所选模式的键集合,
    # 聚合链一致性由 scripts/check_overfit_recent_parity.mjs 断言与 bank raw 口径逐位对照)。
    try:
        tier_map, ma60_map = load_market_tier_map()
        lr_mod, lr_feat = load_loss_rules_recent()
        out["recent"] = build_recent_block(by_date_raw, close_map, trades_by_date_raw, grade_map,
                                           latest_signal, ctx, tier_map, ma60_map, lr_mod, lr_feat)
        print(f"   recent 明细块: {len(out['recent']['rows'])} 行(近 {RECENT_DAYS} 日, "
              f"{sum(1 for r in out['recent']['rows'] if r['k'])} 行带键)")
    except Exception as e:  # noqa: BLE001
        out["recent"] = None   # 明细失败不阻断主产物(前端回退现有 bank)
        print(f"⚠ recent 明细块生成失败(前端回退现有 bank): {e}", file=sys.stderr)

    # 体积控制日志
    print(f"   accuracy.rolling.by_signal {[s for s in out['accuracy']['rolling']['by_signal']]}")
    print(f"   accuracy.rolling.by_grade {[g for g in out['accuracy']['rolling']['by_grade']]} (维度裁剪 {SURFACE_DAYS} 天)")

    # 写文件(A瘦身 2026-08-24): indent=2 → compact separators。indent 纯缩进空格占 64% 体积
    # (线上实测 26.6MB→9.7MB compact), br 压缩后传输同步下降; 字段/数值零变化(json.load 无感)。
    os.makedirs(os.path.dirname(OUT_JSON), exist_ok=True)
    _bind_publication_pair(out, ext_out)
    atomic_write_json(OUT_JSON, out, separators=(",", ":"))
    # B拆分(2026-08-24): ext 文件同 compact 口径落盘(by_k/filtered_by_k), 与主文件同一次打点。
    atomic_write_json(OUT_EXT_JSON, ext_out, separators=(",", ":"))
    print(f"✅ overfit_monitor.json 已写: {OUT_JSON} (compact)")
    print(f"✅ overfit_monitor_ext.json 已写: {OUT_EXT_JSON} (by_k/filtered_by_k 拆分)")

    # 视图摘要
    bt60 = out["accuracy"]["rolling"]["backtest"].get("60", [])
    act60 = out["accuracy"]["rolling"]["actual"].get("60", [])
    print(f"   回测口径近60滚动胜率(末点): {bt60[-1] if bt60 else 'N/A'}")
    print(f"   实盘口径近60滚动胜率(末点): {act60[-1] if act60 else 'N/A'}")
    print(f"   D1={d1} D2={d2} D3={d3} D4={d4} 综合={risk} 等级={risk_level(risk)}")

    # 预警通知
    if alerts:
        deliver_alerts(alerts, dry_run=dry_run)
        out["alerts"] = alerts
    else:
        print("   无触发预警")

    # 回写包含 sent 状态(A瘦身: 同 compact 口径; ext 文件不含 alerts 无需回写)
    atomic_write_json(OUT_JSON, out, separators=(",", ":"))
    if alerts:
        print(f"   (预警记录已回写 {len(alerts)} 条)")


    return out


def _run_delivery_process(cmd, env, timeout):
    """整链墙钟；文件承接输出，避免管道/孙进程持管道导致回收等待无界。"""
    import signal
    import tempfile
    # 子进程独立会话；仅回收自己这组进程，不碰其它上传任务的锁/进程。
    with tempfile.TemporaryFile(mode="w+b") as log:
        proc = subprocess.Popen(cmd, env=env, stdout=log, stderr=log, start_new_session=True)
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
            # 即使直接子进程已退出，也清掉同组仍持锁/忽略TERM的孙进程。
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=2)
            rc = 124
            print(f"✗ R2_UPLOAD_TIMEOUT: overfit 发布整链超过 {timeout}s，已回收本组", file=sys.stderr)
        log.seek(0, os.SEEK_END)
        size = log.tell()
        log.seek(max(0, size - 12000))
        # 字节尾部可能切断UTF-8字符；诊断容错解码，不覆盖子进程退出码。
        print(log.read(12000).decode("utf-8", errors="replace"), end="", flush=True)
        return rc


def _read_overfit_public(url, expected_size, timeout=30):
    """#374: urllib 403仅表示该客户端被拒；同URL做一次有界curl GET，不降TLS。"""
    import time
    import urllib.error
    import urllib.request

    deadline = time.monotonic() + min(30, timeout)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("公开自验预算已用尽")
    request = urllib.request.Request(url, headers={"Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(request, timeout=remaining) as response:
            # 2026-12-02: overfit 主/ext 上 R2 后带 content-encoding:gzip(仅这两个 key);
            # urllib 不会自动解压, 必须解压回明文再做 len/sha256 公开比对。
            import gzip
            headers = getattr(response, "headers", None)
            encoding = ((headers.get("Content-Encoding") if headers is not None else "") or "").lower()
            if "gzip" in [t.strip() for t in encoding.split(",")]:
                # 有界读取(审查 d2): 明文上限 + 合理 wire 余量(gzip 头尾/分块开销), 与原明文
                # 路径 read(expected_size + 1) 的有界契约对齐; 超限走异常失败路径(不静默接收)。
                limit = expected_size + 65536
                wire = response.read(limit + 1)
                if len(wire) > limit:
                    raise ValueError(f"公开自验响应超限(>{limit}B): {url}")
                return gzip.decompress(wire)
            return response.read(expected_size + 1)
    except urllib.error.HTTPError as exc:
        if exc.code != 403:
            raise
        exc.close()

    # 不重试其它HTTP/传输失败；不改URL/UA，不读取个人curlrc，不跟随重定向。
    print(f"overfit public verifier: urllib HTTP403; curl fallback {url}", file=sys.stderr)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("urllib HTTP403; curl未开始，请求预算已用尽")
    try:
        import certifi
        result = subprocess.run([
            "curl", "--disable", "--silent", "--show-error", "--fail", "--compressed",
            "--proto", "=https", "--cacert", certifi.where(),
            "--connect-timeout", str(min(10, remaining)), "--max-time", str(remaining),
            "--max-filesize", str(expected_size), "--header", "Cache-Control: no-cache",
            "--write-out", "\n%{http_code}", "--url", url,
        ], capture_output=True, timeout=remaining, check=False)
    except (OSError, subprocess.TimeoutExpired, ImportError) as exc:
        # 不打印argv/env/响应体/潜在带代理凭据的stderr；类型+exit/http保留真实失败身份。
        raise RuntimeError(f"urllib HTTP403; curl {type(exc).__name__}: {url}") from None
    public, separator, status = result.stdout.rpartition(b"\n")
    http = status.decode("ascii", errors="replace") if len(status) == 3 and status.isdigit() else "unknown"
    if result.returncode or not separator or http != "200":
        raise RuntimeError(f"urllib HTTP403; curl rc={result.returncode} HTTP={http}: {url}")
    print(f"overfit public verifier: urllib HTTP403; curl rc=0 HTTP=200: {url}", file=sys.stderr)
    return public


def _verify_overfit_public_pair(payloads, remaining_work=None):
    """仅GET四个既有公开URL；上线后可直接复用此函数作只读验收，无锁/上传/通知。"""
    import hashlib

    names = ("overfit_monitor.json", "overfit_monitor_ext.json")
    if len(payloads) != len(names):
        raise ValueError("公开自验必须提供精确主/ext pair")
    for host in ("ss.fx8.store", "ssd.fx8.store"):
        for name, payload in zip(names, payloads):
            budget = remaining_work() if remaining_work is not None else None
            timeout = min(30, budget) if budget is not None else 30
            public = _read_overfit_public(f"https://{host}/data/{name}", len(payload), timeout)
            if len(public) != len(payload):
                raise ValueError(f"公开内容长度未对齐: {host}/{name} {len(public)}!={len(payload)}")
            if hashlib.sha256(public).digest() != hashlib.sha256(payload).digest():
                raise ValueError(f"公开内容未对齐: {host}/{name}")


def _overfit_publication_day():
    """发布日固定为北京时间；测试注入此边界，不替换全局datetime。"""
    from datetime import datetime, timedelta, timezone
    return datetime.now(timezone(timedelta(hours=8))).date().isoformat()


def _overfit_seconds_to_midnight():
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone(timedelta(hours=8)))
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return (midnight - now).total_seconds()


def _backup_catchup_phase(uploader):
    """主对象发布+公开核验成功后的旧版备份补传(2026-11-30 发布解耦, 独立预算)。

    失败只打 warning、不改变本 worker 的 rc(主文件成功即 rc=0); 仍失败的 deferred 备份
    由 upload_r2.backup_catchup 发告警(§25 备份失败不能静默), 次日发布会自动再试。
    独立预算取 min(上限 90s, 当前内层剩余 + 90s): +90s 仍小于 publish_overfit 留给父进程
    的 120s 余量, 不会把 worker 顶到父进程 subprocess 墙钟之外。
    """
    fn = getattr(uploader, 'backup_catchup', None)
    if fn is None:
        return None
    try:
        try:
            cap = max(0, min(180, int(os.environ.get('R2_BACKUP_CATCHUP_BUDGET') or '90')))
        except ValueError:
            cap = 90
        if cap <= 0:
            print("overfit 旧版备份补传已禁用(R2_BACKUP_CATCHUP_BUDGET=0)", flush=True)
            return None
        remaining = uploader._remaining_work()
        slot = float(cap) if remaining is None else min(float(cap), max(0.0, remaining) + 90.0)
        if slot < 5:
            print("overfit 旧版备份补传跳过(剩余预算不足 5s)", flush=True)
            return None
        reopen = getattr(uploader, '_work_budget_reopen', None)
        if reopen is not None:
            reopen(int(slot), 'backup-catchup')
        print(f"overfit 旧版受保护备份补传(独立预算 {slot:.0f}s)", flush=True)
        return fn(time.monotonic() + slot)
    except (Exception, SystemExit) as exc:
        print(f"⚠ overfit 旧版备份补传失败(主发布已完成, rc 不受影响): "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return None


def _delivery_worker():
    """持原data域/全局屏障锁读当前产物；不暂存旧快照，不计算/发模型预警。"""
    from pathlib import Path
    import atexit
    import upload_r2 as uploader
    # #462 修③(2026-12-29, 举一反三): 本进程经 r2_safe_write 写受保护键, retry 级事件
    # 轮级汇总同款接线(upload_r2 __main__ 同款 atexit; L48: env R2_RETRY_SUMMARY_DISABLE=1
    # 关死发送, 测试 conftest 已 setdefault)。
    atexit.register(uploader._retry_round_summary_atexit, "overfit_delivery")

    names = ["overfit_monitor.json", "overfit_monitor_ext.json"]
    uploader.guard_repo_default("upload-data-files")
    lock = uploader._acquire_lock_for_command("upload-data-files", names, skip_if_locked=True)
    if lock is uploader._SKIP_R2_LOCKED:
        print("SKIPPED_LOCKED: 计算结果保留，发布未完成；可 --publish-only 补传", file=sys.stderr)
        return 75
    if lock is None:
        return 75
    stage = "artifact_validation"
    try:
        uploader._work_budget_begin("overfit-delivery")
        paths = [Path(OUT_JSON), Path(OUT_EXT_JSON)]
        payloads = [p.read_bytes() for p in paths]
        generations = [json.loads(b).get("generated_at") for b in payloads]
        publication_runs = [json.loads(b).get('publication_run_id') for b in payloads]
        import re
        if (not isinstance(publication_runs[0], str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', publication_runs[0])
                or publication_runs[0] != publication_runs[1]):
            raise ValueError('主/ext 缺少同轮 publication_run_id；旧产物需正常计算重生，不能补造身份')
        if not generations[0] or generations[0] != generations[1]:
            raise ValueError("主/ext 不同代，拒绝发布")
        from datetime import datetime
        generation_day = datetime.strptime(generations[0], "%Y-%m-%d %H:%M").date().isoformat()
        publication_day = os.environ.get("OVERFIT_PUBLISH_DATE") or _overfit_publication_day()
        if generation_day != publication_day or publication_day != _overfit_publication_day():
            raise ValueError("主/ext 非本次北京时间当日产物，拒绝跨日/过期发布")
        from check_overfit_split_parity import check
        if check(None, OUT_JSON, OUT_EXT_JSON) != 0:
            raise ValueError("主/ext 原有结构校验失败，拒绝发布")
        if publication_day != _overfit_publication_day():
            raise ValueError("校验期间跨日，拒绝发布旧产物")
        # 原命令保留S3重试、独立产物登记与/data/缓存清理；仅缩小取件范围。
        stage = "upload"
        uploader.cmd_upload_data_files(names)
        print("R2_UPLOAD_COMMAND_COMPLETED: 两件上传命令完成，开始核公开副本", flush=True)
        stage = "public_verification"
        _verify_overfit_public_pair(payloads, remaining_work=uploader._remaining_work)
        if payloads != [p.read_bytes() for p in paths]:
            raise ValueError("发布期间本地产物变化，需补传当前代")
        if publication_day != _overfit_publication_day():
            raise ValueError("发布期间跨日，不确认旧产物为当日交付")
        print(f"overfit 发布已核验: 主/ext {generations[0]}，两站逐字节一致", flush=True)
        # 主文件已发布+核验成功 ⇒ 本 worker rc 由主文件决定; 旧版备份补传独立预算、失败不阻断。
        _backup_catchup_phase(uploader)
        try:
            from ops_business_evidence import record_publication, identity_for_bytes
            from r2_export_proof import output_record
            outputs = {name: output_record(payload) for name, payload in zip(names, payloads)}
            record_publication(REPO, 'overfit', os.environ['OPS_BUSINESS_RUN'], os.environ['OPS_BUSINESS_STARTED'],
                               outputs, outputs, [identity_for_bytes(name, payload) for name, payload in zip(names, payloads)], 2, 2,
                               publication_run_id=publication_runs[0])
        except Exception:
            pass  # Evidence must not change the publication result.
        return 0
    except (Exception, SystemExit) as exc:
        # 76仅表示公开交付未确认，不能当作PUT失败；原上传器的非零保留在upload阶段。
        marker = "R2_PUBLIC_UNCONFIRMED" if stage == "public_verification" else "R2_UPLOAD_INCOMPLETE"
        print(f"✗ {marker}: stage={stage} {exc}；产物保留，可 --publish-only 补传", file=sys.stderr)
        return 76 if stage == "public_verification" else 1
    finally:
        uploader._release_r2_upload_lock(lock)


def publish_overfit():
    """锁短暂占用后自动补传；所有尝试共享原总预算，不重算/重发预警。"""
    env = force_env(dict(os.environ), REPO)
    env["R2_UPLOAD_LOCK_DOMAIN"] = "data"
    env["R2_UPLOAD_LOCK_TIMEOUT"] = "240"
    # 旧链600s单请求×5次+15s退避=3015s > 960s外墙，且未启用工作预算。
    # #223④ 基预算不增；等锁仍让路；请求/工作/整链三层均有界。
    try:
        _r2_skip_retry = max(0, min(60, int(env.get("R2_UPLOAD_SKIP_RETRY_SECS") or "60")))
    except ValueError:
        _r2_skip_retry = 60
    env["R2_UPLOAD_SKIP_RETRY_SECS"] = str(_r2_skip_retry)
    _r2_timeout = _r2_upload_timeout() + _r2_skip_retry
    env["R2_UPLOAD_HTTP_TIMEOUT"] = "30"
    publication_day = _overfit_publication_day()
    env["OVERFIT_PUBLISH_DATE"] = publication_day
    # 留出子进程组TERM/KILL回收余量，已在上传的尝试也不能无限跨过北京时间午夜。
    day_budget = max(0, _overfit_seconds_to_midnight() - 5)
    if day_budget <= _r2_skip_retry + 120:
        print("✗ overfit 当日剩余时间不足以等锁/核公开副本，拒绝跨日补传", file=sys.stderr)
        return 1
    deadline = time.monotonic() + min(_r2_timeout, day_budget)
    rc = 75
    for attempt in range(1, 9):
        if publication_day != _overfit_publication_day():
            print("✗ overfit 发布恢复跨日，停止补传旧产物", file=sys.stderr)
            rc = 1
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        env["R2_UPLOAD_WORK_TIMEOUT"] = str(max(1, int(remaining - _r2_skip_retry - 120)))
        print(f"overfit 发布尝试 {attempt}/8，剩余总预算 {remaining:.1f}s", flush=True)
        rc = _run_delivery_process([sys.executable, os.path.join(SCRIPT_DIR, "overfit_monitor.py"),
                                    "--delivery-worker"], env, remaining)
        # 75只表示尚未取得锁/尚无PUT；其它错误保留身份，避免重复上传/轰炸通知。
        if rc != 75 or attempt == 8:
            break
        # 不为最后一次尝试重置预算；留下等锁+公开验证余量，耗尽仍返回75。
        if deadline - time.monotonic() <= 30 + _r2_skip_retry + 120:
            break
        print("overfit 发布锁仍占用，30s后仅重试发布", flush=True)
        time.sleep(30)
    if rc:
        print(f"✗ overfit 计算产物保留，发布未完成(rc={rc})；用 --publish-only 补传", file=sys.stderr)
    return rc


def main():
    parser = argparse.ArgumentParser(description="过拟合监控每日打点 + 系維指标")
    parser.add_argument("--rebuild", action="store_true", help="全量历史回算(一次性, 建曲线)")
    parser.add_argument("--dry-run", action="store_true", help="不打点, 试评估+试发预警")
    parser.add_argument("--publish-only", action="store_true", help="仅受控补传当前主/ext，不重算/不发模型预警")
    parser.add_argument("--delivery-worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.delivery_worker and (args.dry_run or args.rebuild or args.publish_only):
        parser.error("--delivery-worker 不允许与计算/试跑参数混用")
    if args.publish_only and (args.rebuild or args.dry_run or os.environ.get("OVERFIT_SKIP_R2") == "1"):
        parser.error("--publish-only 不允许重算/试跑/跳过发布")
    if os.environ.get('OPS_DELIVERY_EVIDENCE_ENABLED') == '1' and not args.dry_run and not args.delivery_worker:
        try:
            from ops_business_evidence import record_result, stamp, now
            import uuid
            os.environ.setdefault('OPS_BUSINESS_RUN', os.environ.get('INVOCATION_ID') or uuid.uuid4().hex)
            os.environ.setdefault('OPS_BUSINESS_STARTED', stamp(now()))
            record_result(REPO, 'overfit', run_id=os.environ['OPS_BUSINESS_RUN'], started_at=os.environ['OPS_BUSINESS_STARTED'])
        except Exception:
            pass
    if args.delivery_worker:
        guard_deploy_source_tree(REPO)
        return _delivery_worker()
    if not args.publish_only:
        build_output(rebuild=args.rebuild, dry_run=args.dry_run)
    if args.dry_run or os.environ.get("OVERFIT_SKIP_R2") == "1":
        print("overfit 本次仅计算，发布交上游负责(未核验公开交付)")
        return 0
    guard_deploy_source_tree(REPO)
    rc = publish_overfit()
    if rc and os.environ.get('OPS_DELIVERY_EVIDENCE_ENABLED') == '1':
        try:
            record_result(REPO, 'overfit', run_id=os.environ['OPS_BUSINESS_RUN'], started_at=os.environ['OPS_BUSINESS_STARTED'],
                          status='failure', reason='publication_incomplete', finished_at=stamp(now()))
        except Exception:
            pass
    return rc



if __name__ == "__main__":
    sys.exit(main())
