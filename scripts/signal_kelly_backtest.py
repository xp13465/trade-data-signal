#!/usr/bin/env python3
"""信号凯利回测 - 16 象限 × 10 卖出模式 × 5 周期。

对每条买信号(buy/buy_aux/buy_special/buy_backup),买入该信号对应指数的 track_score
第一名 ETF(10000 元,含费率),按 10 种卖出模式(A=固定10天 / B=3% / C=5% / D=7% 止盈或满期;
E=持有5天 / F=持有15天 / J=固定20天 不止盈 / G=卖出信号 / H=卖出+追止损 / I=追关注加追止损)各自卖出,
统计胜率/盈亏比/凯利 f*。

G/H/I 为信号驱动卖出(移植 simulate_trade.py sell_types 机制到每笔交易独立):
  G: 对应指数后续第一个 sell 信号日卖出, 无 sell 信号则持有至回测结束
  H: sell OR sell_stop_loss 任一信号(取最早日)触发卖出
  I: G 的基础上, buy_special(追关注)交易额外受 sell_stop_loss 约束(即追关注用 H 逻辑)

16 并列象限(非交叉,同一信号可同时归多组):
  - 评级 3 象限: rating_high/mid/low (按 signal_stats 10d score ≥0.75/≥0.55/<0.55)
  - ETF 归类 4 象限: etf_strong/related/approx/has_track (按第一名 ETF track_tier;
    has_track=none/null 两档: none 即 track_score 30-49 弱跟踪、null 即 track_score<30 或
    数据不足(N<30 无分), 与首页筛选档4口径「track_tier=none/null(跟踪分<50或数据不足)」统一,
    2026-08-24 用户拍板修复——初版实现只装 none 漏装 null 属实现 bug, 见
    docs/kelly/analysis/has-track-caliber-fix-plan-20260824.md)
  - 信号类型 4 象限: sig_main/buy, sig_aux/buy_aux, sig_special/buy_special, sig_backup/buy_backup
  - 指数大类 5 象限: mkt_a(A股宽基) / mkt_hk(港股) / mkt_global(全球) / mkt_industry(申万行业) / mkt_concept(概念)

5 周期: y1(近 1 年) / y3(近 3 年) / y5(近 5 年) / y10(近 10 年) / all(全部)

用法:
  python3 scripts/signal_kelly_backtest.py                     # 默认输出 static-site/data/
  python3 scripts/signal_kelly_backtest.py --output PATH.json  # 指定输出路径
"""
import argparse
import bisect
import json
import os
os.environ.setdefault("NOTIFY_SOURCE", os.path.basename(__file__))  # #245 批2 W1: 台账 source 溯源
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import yaml

# ── 路径 ──────────────────────────────────────────────────────────────────────
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))  # trade/scripts/
ROOT = os.path.dirname(SCRIPT_DIR)                        # trade/

# 复用 simulate_trade 的费率函数 + ETF 价格加载
sys.path.insert(0, SCRIPT_DIR)
sys.path.insert(0, ROOT)
from simulate_trade import (  # noqa: E402
    _buy_with_fees, _sell_with_fees, _is_sh_etf,
    COMMISSION_RATE, SLIPPAGE, MIN_COMMISSION, TRANSFER_FEE_RATE_SH,
)
from app.db import get_conn  # noqa: E402
from app.collector.nav_placeholder_defense import is_placeholder_row, trading_gap_between  # noqa: E402
from delivery_evidence import (evidence_stage, capture_loaded, capture_event, capture_write, validate_backtest_outputs, capture_sql_rows)
from util_atomic import atomic_write_text, atomic_write_json  # noqa: E402  (原子写公共模块, 2026-09-21 同类错误面根治)
# #254 就绪闸判定器(单一事实源): 逐码分类后的豁免匹配/verdict 计算与 decider CLI 同一函数(零漂移)
from kelly_intraday_gate_decider import (  # noqa: E402
    evaluate as _gate_evaluate,
    load_state as _gate_load_state,
    write_report as _gate_write_report,
)

# 凯利回测默认费率(保持该回测的既定口径, 不受 simulate_trade 重构影响)
# simulate_trade._sell_with_fees 重构后默认新增印花税万5 + 过户费沪深统一;
# 凯利回测按原口径走: 佣金万3 min5 + 滑点千1 + 沪市过户费万0.1(仅沪市 ETF) + 印花税恒0
# (与 purpose-notes lab.sigkelly "费率口径/ETF档印花税恒0" 公示一致, 避免重构侧漏到凯利)
_KELLY_FEE_CONFIG = {
    'buy_commission': COMMISSION_RATE,
    'sell_commission': COMMISSION_RATE,
    'stamp_tax': 0.0,
    'transfer_fee': TRANSFER_FEE_RATE_SH,
    'transfer_fee_mode': 'sh',
    'slippage': SLIPPAGE,
    'slippage_mode': 'fixed',
    'slippage_sigma': 0.0,
    'min_commission': MIN_COMMISSION,
}

# ── 常量 ──────────────────────────────────────────────────────────────────────
BUY_AMOUNT = 10000         # 每笔买入金额(元) -- 1000->10000 降低最低佣金占比(往返费率~1%->~0.3%)
HOLD_DAYS = 10             # 默认最大持有交易日(ABCD 模式用; E=5/F=15 per-mode 覆盖)
# 买入价口径: 1=次日开盘(真实跟单口径, v1.1.4 起默认, 见 kelly-nextday-open-backtest.md)
#            0=信号日收盘等价 accum_nav(旧基线, 用于回退验证)
KELLY_BUY_NEXTDAY = int(os.environ.get("KELLY_BUY_NEXTDAY", "1"))
# 基笔唯一化三表导出开关(L42 数据瘦身步1, 2026-09-20): 默认 0 关闭,
# 开=在 main() 末尾额外生成 signal_kelly_trades_unique.json(主档)/ _sdc_unique.json(sdc 双套),
# 由 quadrants 中间态拆出「主表(20 共享字段+4 qk 归属)+ 变体表(8 卖出字段×11 mode)」,
# 消除同一基笔 4qk×10mode=40 倍重复膨胀(75MB→~5MB)。关=完全不生成三表, 现有产物零变化;
# 注意: 开关默认关, compute_intraday 共用 _build_outputs 不受影响(盘中档无膨胀, 唯一化无必要)。
KELLY_UNIQUE_EXPORT = int(os.environ.get("KELLY_UNIQUE_EXPORT", "0"))
# 份额折算伪跳空阈值(|次日open/信号日close - 1| > 该值即剔除该笔, 见报告 §1.4)
PSEUDO_GAP_EXCLUDE = 0.20
# 数据截止日(仅用于自验复现报告 §2.1 数字, 默认不设=全量; 不进线上默认路径)
KELLY_ASOF = os.environ.get("KELLY_ASOF", "")
# 入样信号白名单(§23.6 单一事实源 = config/universe_rules.yaml buy_whitelist, 此处为对齐副本)。
# 改动必须与 yaml 同步, 并跑 scripts/check_universe_alignment.py 对称校验(断言3 会拦截白名单漂移)。
BUY_SIGNALS = ("buy", "buy_aux", "buy_special", "buy_backup")

# 信号类型优先级(冻结表类型漂移兜底用;越低越优先, 与 scripts/nextday_plan_generator.py _SIG_RANK
# 同源同序: buy_backup > buy > buy_aux > buy_special > 空)。单一事实源 = nextday_plan_generator._SIG_RANK
# (K=1 排序用), 此处为对齐副本防循环 import。见 L226 附近 _signal_key 兜底注释。
_SIG_RANK = {"buy_backup": 0, "buy": 1, "buy_aux": 2, "buy_special": 3, "": 9}

SELL_MODES = {
    "A": {"label": "固定10天", "hold_days": 10, "stop_profit": None},
    "B": {"label": "3%止盈",   "hold_days": 10, "stop_profit": 0.03},
    "C": {"label": "5%止盈",   "hold_days": 10, "stop_profit": 0.05},
    "D": {"label": "7%止盈",   "hold_days": 10, "stop_profit": 0.07},
    "E": {"label": "持有5天",  "hold_days": 5,  "stop_profit": None},
    "K": {"label": "固定9天", "hold_days": 9, "stop_profit": None},
    "F": {"label": "持有15天", "hold_days": 15, "stop_profit": None},
    "J": {"label": "固定20天", "hold_days": 20, "stop_profit": None},
    # G/H/I: 信号驱动卖出(每笔交易查对应指数后续 sell/sell_stop_loss 信号, 无则持有至回测结束)
    # desc=短说明(前端 modeDesc 用); guidance_desc=完整跟单文案(_guidance 用, 与 desc 同源一处维护)
    "G": {"label": "卖出信号",   "hold_days": None, "stop_profit": None, "signal": True,
          "sell_types": ("sell",), "desc": "指数卖出信号触发",
          "guidance_desc": "对应指数卖出信号(sell)触发卖出，无信号则持有至回测结束"},
    "H": {"label": "卖出+追止损", "hold_days": None, "stop_profit": None, "signal": True,
          "sell_types": ("sell", "sell_stop_loss"), "desc": "卖出或追止损信号触发",
          "guidance_desc": "对应指数卖出信号(sell)或追止损信号(sell_stop_loss)任一触发卖出"},
    "I": {"label": "追关注加追止损", "hold_days": None, "stop_profit": None, "signal": True,
          "sell_types": ("sell",), "special_sell_types": ("sell", "sell_stop_loss"),
          "desc": "追关注额外受追止损约束",
          "guidance_desc": "对应指数卖出信号(sell)触发卖出；追关注(buy_special)交易额外受追止损信号(sell_stop_loss)约束"},
}

PERIODS = {
    "y1":  {"label": "近1年", "cutoff": None},  # 运行时动态算
    "y3":  {"label": "近3年", "cutoff": None},
    "y5":  {"label": "近5年", "cutoff": None},
    "y10": {"label": "近10年", "cutoff": None},
    "all": {"label": "全部", "cutoff": "0"},
}

RATING_HIGH = 0.75
RATING_MID = 0.55

# 大盘择时(MA60)过滤 - 降亏toggle后端注入
MARKET_FILTER_MA_WINDOW = 60
A_STOCK_MARKETS = {"a", "concept", "industry"}  # 仅A股类按大盘择时, hk/global标true不过滤

QUADRANT_META = {
    # 评级 3 象限(互斥,覆盖全体有 score 的信号)
    "rating_high":   {"label": "高评级信号", "desc": "技术参考点综合把握度 score≥0.75"},
    "rating_mid":    {"label": "中评级信号", "desc": "0.55≤score<0.75"},
    "rating_low":    {"label": "低评级信号", "desc": "score<0.55"},
    # ETF 归类 4 象限(评级的子集; 2026-08-24 起 none+null 同归 has_track, 与首页筛选档4口径统一)
    "etf_strong":    {"label": "强关联ETF",  "desc": "track_tier=strong (track_score≥75)"},
    "etf_related":   {"label": "相关ETF",    "desc": "track_tier=related (60-74)"},
    "etf_approx":    {"label": "近似ETF",    "desc": "track_tier=approx (50-59)"},
    "etf_has_track": {"label": "有跟踪ETF",  "desc": "track_tier=none/null (track_score<50 或数据不足: none=30-49弱跟踪, null=<30极弱或N<30无分)"},
    # 信号类型 4 象限(按 signal 字段, 互斥覆盖全体买信号)
    "sig_main":      {"label": "主关注",     "desc": "buy 主关注核心买入信号"},
    "sig_aux":       {"label": "辅关注",     "desc": "buy_aux 辅助买入信号"},
    "sig_special":   {"label": "追关注",     "desc": "buy_special 追涨信号"},
    "sig_backup":    {"label": "备关注",     "desc": "buy_backup 备选信号"},
    # 指数大类 5 象限(按 indicators.yaml market 字段, 互斥覆盖全体有 ETF 映射的信号)
    "mkt_a":         {"label": "A股宽基/红利", "desc": "market=a (上证/深证/沪深300/中证500/创业板/科创/北证/红利等)"},
    "mkt_hk":        {"label": "港股",       "desc": "market in (hk,hk_industry) (恒生/恒生科技/恒生国企/港股板块)"},
    "mkt_global":    {"label": "全球/欧美/国债", "desc": "market=global (道琼斯/纳指/标普/国债等)"},
    "mkt_industry":  {"label": "申万行业",   "desc": "market=industry (31个申万一级行业)"},
    "mkt_concept":   {"label": "概念/主题",   "desc": "market=concept (同花顺/中证概念主题)"},
}

# signal 字段 -> 信号类型象限 key
SIG_QUAD_MAP = {
    "buy": "sig_main",
    "buy_aux": "sig_aux",
    "buy_special": "sig_special",
    "buy_backup": "sig_backup",
}

# indicators.yaml market 字段 -> 指数大类象限 key
MARKET_QUAD_MAP = {
    "a": "mkt_a",
    "hk": "mkt_hk",
    "hk_industry": "mkt_hk",  # 港股板块归入港股大类
    "global": "mkt_global",
    "industry": "mkt_industry",
    "concept": "mkt_concept",
}

# trades 列式文件 schema(列式存储, 每 quadrant x mode 存 all 周期全量, 前端按 cutoff 过滤 y1/y3)。
# 单一事实源: overfit_monitor.py 直接 import 本常量(不再各自硬编码), 防列序漂移
# (2026-08-23 21列 / 2026-09-15 26列两次同款病灶, 见 docs/kelly/analysis/ov-parity-fail-rootcause-20260916.md)。
TRADE_FIELDS = ["signal_date", "index_id", "signal", "buy_date", "sell_date", "etf_code", "etf_name",
                "track_tier", "track_score", "match_method", "track_low_confidence",
                "buy_price", "sell_price", "shares", "profit", "return_pct",
                "hold_days", "sell_reason", "current_price", "real_buy_price", "real_buy_date",
                "real_current_price",
                "market_state", "market_tier", "market_tier_all", "market_tier_cyb", "rating",
                # 2026-11-24 新增第 28 列(追加在末尾, 既有 27 列索引/列序零位移):
                # MA3连3日降亏打标, 取值 "hit"(连3日收盘均低于各自MA3, 建议回避) /
                # "miss"(不满足) / "na"(T日收盘缺失/历史不足/无ETF, 保守放行不剔除)。
                # 判定日 = 买入信号日 T, 数据 = 该笔交易 ETF 的 etf/{code}-all.json 前复权 close
                # (self ETF 走 index_daily.close); 判定逻辑单一事实源 = app/ma3.py, 与首页信号
                # 打标同一份(§5.4⑦)。该列是基笔级常量(同基笔 10 个 mode 全同), 见 _build_unique_tables
                # 的 share_fields。
                "ma3"]


# ── MA3 连3日降亏打标(2026-11-24, 判定单一事实源 = app/ma3.py) ────────────────
# 与首页 signal 打标同一份判定/数据源解析(§5.4⑦ 防第二份实现漂移): 非 self ETF 读
# static-site/data/etf/{code}-all.json 前复权 close; self ETF(指数本体即ETF, 如 511260)
# 读 index_daily.close。缓存独立于首页侧(本进程只跑回测, 与 app/queries 的进程内缓存互不影响)。
# 防前视: 只用信号日 T 及之前的收盘(app.ma3.ma3_consec_below 内切片), T 日收盘缺失/历史不足 → "na"。
_MA3_BT_ETF_CACHE = {}     # code -> (mtime, {date: close})
_MA3_BT_INDEX_CACHE = {}   # index_id -> {date: close}


def _ma3_bt_etf_data_dir():
    """回测侧 ETF 历史目录(环境变量 MA3_ETF_DATA_DIR 优先, 供特殊部署/验证指向数据仓)。"""
    from app.ma3 import ma3_etf_data_dir
    return ma3_etf_data_dir(os.path.join(ROOT, "static-site", "data"))


def _ma3_bt_etf_close_map(code):
    from app.ma3 import ma3_etf_close_map
    return ma3_etf_close_map(code, _ma3_bt_etf_data_dir(), _MA3_BT_ETF_CACHE)


def _ma3_bt_index_close_map(iid):
    """index_daily.close 序列(分支口径与 app/queries.py overview 的 _load_close_map 逐处同源:
    g./s. 合成指数读 daily_metric/score_daily 的 value, 其余读 index_daily.close)。
    self ETF 实际都落 index_daily 分支; 另两支仅为防 g./s. 前缀 self 指数静默读空转 na。"""
    if not iid:
        return {}
    if iid in _MA3_BT_INDEX_CACHE:
        return _MA3_BT_INDEX_CACHE[iid]
    m: dict = {}
    conn = get_conn()
    try:
        if iid.startswith("g."):
            rows = conn.execute(
                "SELECT date, value FROM daily_metric WHERE metric_id=? AND value IS NOT NULL",
                (iid[2:],)).fetchall()
        elif iid.startswith("s."):
            rows = conn.execute(
                "SELECT date, value FROM score_daily WHERE score_id=? AND value IS NOT NULL",
                (iid[2:],)).fetchall()
        else:
            rows = conn.execute(
                "SELECT date, close FROM index_daily WHERE index_id=? AND close IS NOT NULL",
                (iid,)).fetchall()
        for r in rows:
            if isinstance(r[1], (int, float)):
                m[str(r[0])] = float(r[1])
    finally:
        conn.close()
    _MA3_BT_INDEX_CACHE[iid] = m
    return m


def _ma3_trade_tag(sig_date, iid, etf_code, match_method):
    """单笔打标 -> "hit"/"miss"/"na"(判定逻辑全部委托 app.ma3, 本函数只做状态码映射)。"""
    from app.ma3 import ma3_tag_etf
    tag = ma3_tag_etf(etf_code, match_method, sig_date, iid,
                      _ma3_bt_index_close_map, _ma3_bt_etf_close_map)
    if tag.get("status") != "ok":
        return "na"
    return "hit" if tag.get("hit") else "miss"


# ── 数据加载 ──────────────────────────────────────────────────────────────────

def _load_signal_stats():
    """读 signal_stats.json: 优先 static-site/data/(export 最新版), 回退 data/(根目录)。"""
    for p in [
        os.path.join(ROOT, "static-site", "data", "signal_stats.json"),
        os.path.join(ROOT, "data", "signal_stats.json"),
    ]:
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                return capture_loaded(os.path.basename(p), json.load(f), resolved_path=os.path.abspath(p))
    raise FileNotFoundError("signal_stats.json 未找到 (static-site/data/ 和 data/ 都没有)")


def _load_board_etf_map():
    """读 board_etf_map.json (data/ 根目录)。"""
    p = os.path.join(ROOT, "data", "board_etf_map.json")
    if not os.path.exists(p):
        raise FileNotFoundError(f"board_etf_map.json 未找到: {p}")
    with open(p, encoding="utf-8") as f:
        return capture_loaded(os.path.basename(p), json.load(f), resolved_path=os.path.abspath(p))


# ── 换标漂移修复: 每信号事件 ETF 选择冻结落盘(#58) ────────────────────────────
# 背景: 原 _build_best_etf 每次回测都读当前 board_etf_map.json 取每指数当前 track_score 最高 ETF,
# 并把该 ETF 指派给该指数所有历史信号日。一旦某 index 的 best ETF 被另一只反超, 该 index 全部历史成交
# 整批从旧代码切到新代码(旧记录删除、新代码独立行情重算收益)——换标漂移。
# 修复: 历史成交应按"信号日当时的 index→ETF 映射"固化; 因无历史映射快照(见 Q1), 采用冻结落盘方案:
# 对每个已出现的信号事件 (date|index_id|signal), 首次回测时固化其 ETF 选择到持久化查找表
# data/signal_kelly_etf_freeze.json; 之后 board_etf_map 的 best ETF 变更只影响「新出现的信号事件」,
# 不改写已固化的历史成交。换标只影响未来新信号。

# freeze 文件路径默认为 data/ 根目录(非 git 提交的运行时持久化数据)
ETF_FREEZE_PATH_ENV = "SIGNAL_KELLY_ETF_FREEZE_PATH"


def _etf_freeze_path():
    p = os.environ.get(ETF_FREEZE_PATH_ENV)
    if p:
        return p
    return os.path.join(ROOT, "data", "signal_kelly_etf_freeze.json")


def _signal_key(date, iid, sig):
    """信号事件的唯一键: date|index_id|signal。"""
    return f"{date}|{iid}|{sig}"


# ── 冻结表键「信号类型漂移」读取侧兜底(2026-09-22 根治) ────────────────────────
# 背景(memory freeze-key-signal-type-drift): 冻结表键含信号类型字段(date|index|signal)。
# 信号类型会被盘中快照全量重算改写(buy→buy_aux, 9/18 sz_div 实例), 冻结时写的键是当时类型
# (如 20260918|sz_div|buy), 重算后 signal_daily 现值是 buy_aux → 精确键 20260918|sz_div|buy_aux
# 查不到 → 冻结分时点防御闸按「历史信号未冻结」拒绝补冻 → 该信号交易跳过 + --severe 告警。
# 铁律约束:
#   - 冻结表本体不动(L292 只读旁路, 不删不改键), 兜底发生在读取侧。
#   - 不得破坏防前视语义: 兜底返回的仍是「信号发生时点」固化的冻结 ETF 值, 只是放宽「类型」维度;
#     绝不回退读当前 board_etf_map。
#   - 不得削弱防御闸: 非类型漂移的真缺失(该 date|index 从没冻结过)仍照常拒绝补冻 + 告警。
# 取键策略: 精确匹配 date|index|signal 失败时, 按 date|index|* 兜底; 若同 (date,index) 有多个
# 信号变体, 按 _SIG_RANK(与 nextday_plan_generator/_SIG_RANK 同源, buy_backup>buy>buy_aux>buy_special)
# 取最高者。索引惰性构建一次(冻结表运行时只读, 不增删键, 缓存安全)。
_FREEZE_DI_IDX = None
_FREEZE_DI_IDX_LEN = -1


def _build_freeze_di_idx(freeze):
    """构建 {(date, index_id): (rank, signal, entry)} 兜底索引(惰性)。"""
    idx = {}
    for k, entry in freeze.items():
        parts = k.split("|")
        if len(parts) != 3:
            continue
        d, iid, sig = parts
        r = _SIG_RANK.get(sig, 9)
        cur = idx.get((d, iid))
        if cur is None or r < cur[0]:
            idx[(d, iid)] = (r, sig, entry)
    return idx


def _freeze_fallback(freeze, date, iid):
    """精确键缺失时按 (date, index) 兜底取冻结值; 无则返回 None。

    索引随 freeze 长度变化惰性重建(运行中新信号会就地补冻结写新键, len 变化即视为迁移)。
    """
    global _FREEZE_DI_IDX, _FREEZE_DI_IDX_LEN
    if _FREEZE_DI_IDX is None or len(freeze) != _FREEZE_DI_IDX_LEN:
        _FREEZE_DI_IDX = _build_freeze_di_idx(freeze)
        _FREEZE_DI_IDX_LEN = len(freeze)
    hit = _FREEZE_DI_IDX.get((date, iid))
    return hit[2] if hit else None


def _load_etf_freeze():
    """读冻结查找表 {signal_key: {code, name, track_tier, ..., frozen_at}}。文件不存在返回 {}。"""
    p = _etf_freeze_path()
    if not os.path.exists(p):
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        capture_loaded("signal_kelly_etf_freeze", data, resolved_path=os.path.abspath(p))
        if isinstance(data, dict):
            return data
    except (json.JSONDecodeError, OSError):
        pass
    return {}


class _FreezePersistenceError(RuntimeError):
    """权威冻结值不可读取或选择冲突；不得沿用内存选择发布结果。"""


_FREEZE_WRITE_ACTIVE = {}  # (pid, thread, canonical path): reject recursive saves, not a mutex


@evidence_stage(data_root=lambda: ROOT, stage="freeze",
                chain_id="market_signal_freeze_plan", object_id="signal_kelly_etf_freeze")
def _save_etf_freeze(freeze):
    """短事务重读、单调合并并原子写；就地返回权威元数据供后续分类使用。

    sidecar 锁不随数据文件 replace/unlink，所有生产保存共用同一 inode。
    普通写盘 OSError 仍交原 caller 可见报告；坏最新文件/异码冲突则禁止发布。
    """
    import fcntl
    import threading

    p = os.path.realpath(_etf_freeze_path())
    owner = (os.getpid(), threading.get_ident(), p)
    if owner in _FREEZE_WRITE_ACTIVE:
        raise _FreezePersistenceError(f"冻结表递归保存被拒绝: {p}")
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        lock = open(p + ".lock", "a")
    except OSError as e:
        raise _FreezePersistenceError(f"冻结锁打开失败: {p}: {type(e).__name__}") from e
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
        except OSError as e:
            raise _FreezePersistenceError(f"冻结锁获取失败: {p}: {type(e).__name__}") from e
        _FREEZE_WRITE_ACTIVE[owner] = True
        try:
            try:
                with open(p, encoding="utf-8") as f:
                    latest = json.load(f)
            except FileNotFoundError:
                latest = {}
            except (OSError, ValueError) as e:
                raise _FreezePersistenceError(f"冻结表最新值读取失败: {p}: {type(e).__name__}") from e
            # 不能用宽松 _load 的 {} 回退覆盖损坏文件，也不能猜损坏 entry 的选择。
            for data in (latest, freeze):
                if not isinstance(data, dict) or any(
                    not isinstance(k, str) or not isinstance(v, dict)
                    or not isinstance(v.get("code"), str) or not v["code"]
                    for k, v in data.items()
                ):
                    raise _FreezePersistenceError(f"冻结表结构无效，拒绝覆盖: {p}")
            merged = dict(freeze)
            reused = 0
            for key, old in latest.items():
                current = freeze.get(key)
                if current is not None and current["code"] != old["code"]:
                    raise _FreezePersistenceError(
                        f"冻结选择冲突: {key!a}: 已固化={old['code']!a}, 本轮={current['code']!a}")
                reused += current is not None and current != old
                merged[key] = old  # 同 ETF 也保留完整旧 metadata/frozen_at
            # 即使随后普通写失败，也不能用另一份同码新元数据构造象限/输出。
            freeze.clear()
            freeze.update(merged)
            if reused:
                print(f"   冻结表复用已固化元数据: {reused} 个同码事件", file=sys.stderr)
            capture_loaded("signal_kelly_etf_freeze", latest, resolved_path=p)
            capture_write(atomic_write_json, p, merged, separators=(",", ":"))
        finally:
            _FREEZE_WRITE_ACTIVE.pop(owner, None)
            fcntl.flock(lock, fcntl.LOCK_UN)


# 2026-09-24 告警降噪 P1: 冻结缺键分级阈值(>=10 大事件 SEVERE / <10 小缺口降 WARN)。
# 依据: 9-18 622 大事件(冻结键与信号类型漂移, 真 P0) vs 9-21 起每天 1 个的重复键
# (读侧兜底 9-22 已接住, 不影响回测结果)——10 以内指向单个重复键/少数信号漂移,
# >=10 指向批量历史暴露(冻结表与生产脱节)需人工核查。证据见 docs/ops/alert-noise-evidence-20260924.md §2.4。
FROZEN_MISSING_SEVERE_THRESHOLD = 10

# 2026-10-11 告警降噪(①, 用户拍板「直接干」): 已确认接受的冻结缺失事件登记表。
# 2026-11-19 方案 B1: accepted[] 条目升级为对象 {key, category, evidence}, 缺证据字段即拒收
# (「无证据不得 accepted」= 11-09 复审铁律); 只登记有双源证据的存量事件, 未登记新事件照报。
# 治根(把「已确认接受」落到数据层使其不再触发): 部分历史信号事件(date < latest_signal_date)
# 在冻结表里完全无键——信号是事后回填进 signal_daily 的(冻结分时点防御闸 2026-09-18 拒绝
# 补冻历史信号), 读侧 _freeze_fallback(2026-09-22, 接「同一 (date,index) 有其它 signal 变体」)
# 也接不住((date,index) 从没冻结过)。这些事件在回测中被跳过, 2026-09-21 用户拍板「接受跳过」。
# 本表把该决定持久化: _alert_frozen_missing 只对不在表内的事件告警。
# 保留判据(不可一刀切静音): 出现表外的新缺键事件(新出现的/异常的/规模超常的)照常告警。
# fail-safe: 表缺失/损坏/格式异常 ⇒ 视为空表(全量告警, 绝不静默吞真告警)。
FROZEN_MISSING_ACCEPTED_PATH = os.path.join(
    ROOT, "config", "signal_kelly_frozen_missing_accepted.json")

# S1(2026-11-28 审查建议): category 白名单——loader 只认已定义的类目。每个类目都对应一份
# 已核证据口径; 新类目必须同批补白名单 + 证据说明, 防拼写错误/未核类目静默混入 accepted。
FROZEN_MISSING_ACCEPTED_CATEGORIES = frozenset({
    "legacy_accepted_20260921_20261011",
    "A_new_listing_etf_no_tradable_historically",
    "B_changed_appeared_chain",
})

# 2026-11-28 返修(审查 B2「降噪必须保留真故障判别维度」): 冻结缺失告警改到告警层做
# 「事件集合指纹」持久去重, 不再靠把事件登记进 accepted 来静音(登记即永久不报, 连真故障
# 嫌疑也一并关掉)。口径:
#   · 状态文件记录「历史上已实际发出过告警的事件键并集」+ 每个集合指纹的 last_reported 时间;
#   · 本次表外事件若全部已在并集内、且同一集合距上次实报 ≤30 天 ⇒ 仅日志、不重复告警;
#   · 同集合距上次实报 >30 天 ⇒ 周期重报一次并刷新时间戳(真故障不会永久沉默, 2026-11-28 拍板);
#   · 只要出现任意新键 ⇒ 集合指纹变化 ⇒ 照常告警(新缺失键必报, 判别力保留);
#   · 「已实报」= notify 返回 status ∈ {sent,digested,suppressed}, **不是 rc==0**
#     (notify 全渠道失败仍 rc=0, 只看 rc 会把失败记成已报 ⇒ 同集合永久静音, 2026-11-28 B1);
#   · 状态缺失/损坏/形状不对 ⇒ fail-open 照常告警(fail-safe: 宁多勿漏)。
# 键形态参考 notify 既有 dedup: `{task}|{keyword}|{md5}` 的稳定指纹前缀。
FROZEN_MISSING_SEEN_ENV = "SIGNAL_KELLY_FROZEN_MISSING_SEEN_STATE"
FROZEN_MISSING_SEEN_PATH = os.path.join(
    ROOT, "data", "alerts", "kelly_frozen_missing_seen.json")
# 同一集合「重报周期」: 距上次实报超过这么多秒, 即使集合不变也重报一次并刷新时间戳。
FROZEN_MISSING_REREPORT_WINDOW = 30 * 24 * 3600
# 同一集合指纹的 notify 层二次去重窗口(与重报周期同值): 状态写失败时仍能吸收短期重复。
FROZEN_MISSING_SET_DEDUP_WINDOW = FROZEN_MISSING_REREPORT_WINDOW


def _load_frozen_missing_accepted():
    """读「已确认接受的冻结缺失事件」登记表 -> set[date|index_id|signal]。

    条目格式(2026-11-19 方案 B1,「无证据不得 accepted」): accepted[] 每条必须是对象且带
    非空 key/category/evidence 三字段; 缺任一字段(含遗留纯字符串条目)⇒ 拒绝该条(该事件
    继续告警), 绝不因格式缺陷静默吞真告警。
    失败/缺失/损坏一律返回空集(fail-safe: 空集 = 全量告警, 不静默)。
    """
    try:
        with open(FROZEN_MISSING_ACCEPTED_PATH, encoding="utf-8") as f:
            data = json.load(f)
        out = set()
        for item in (data.get("accepted") or []):
            if not isinstance(item, dict):
                continue
            key = item.get("key")
            category = item.get("category")
            evidence = item.get("evidence")
            if (isinstance(key, str) and key
                    and isinstance(category, str) and category
                    and category in FROZEN_MISSING_ACCEPTED_CATEGORIES
                    and isinstance(evidence, str) and evidence):
                out.add(key)
        return out
    except (OSError, json.JSONDecodeError, AttributeError, TypeError):
        return set()


def _frozen_missing_seen_path():
    """集合指纹状态文件路径(env 可覆盖, 测试/演练指到临时文件用)。"""
    return os.environ.get(FROZEN_MISSING_SEEN_ENV) or FROZEN_MISSING_SEEN_PATH


def _parse_seen_time(value):
    """状态文件时间戳 -> datetime;格式不对返回 None(由调用方按「过期/无记录」fail-open)。"""
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def _load_frozen_missing_seen():
    """读状态文件 -> (已告警键并集 set, {集合指纹: 上次实报时间 datetime}, ok)。

    缺失/损坏/形状不对 => (set(), {}, False), 由调用方 fail-open 照常告警一次并重写状态。
    兼容首版 schema(只有顶层 fingerprint + updated_at): 无指纹时间表时按该条读出,
    若也缺时间则视为无记录(下次告警即刷新)。
    """
    try:
        with open(_frozen_missing_seen_path(), encoding="utf-8") as f:
            data = json.load(f)
        keys = data.get("seen_keys") if isinstance(data, dict) else None
        if (not isinstance(keys, list)
                or not all(isinstance(k, str) and k.count("|") == 2 for k in keys)):
            return set(), {}, False
        stamps = {}
        raw_stamps = data.get("fingerprints")
        if raw_stamps is not None:
            if not isinstance(raw_stamps, dict):
                return set(), {}, False
            for fp, ts in raw_stamps.items():
                dt = _parse_seen_time(ts)
                if not isinstance(fp, str) or not fp or dt is None:
                    return set(), {}, False
                stamps[fp] = dt
        else:
            fp = data.get("fingerprint")
            dt = _parse_seen_time(data.get("updated_at"))
            if isinstance(fp, str) and fp and dt is not None:
                stamps[fp] = dt
        return set(keys), stamps, True
    except (OSError, json.JSONDecodeError, AttributeError, TypeError):
        return set(), {}, False


def _frozen_missing_set_fingerprint(keys):
    """事件键并集的 sha256(排序后), 作为告警层去重键的指纹段。"""
    import hashlib
    return hashlib.sha256("\n".join(sorted(keys)).encode("utf-8")).hexdigest()


def _save_frozen_missing_seen(keys, stamps=None):
    """原子写「已告警键并集 + 各集合指纹上次实报时间」(参考冻结孤儿基线同一持久化范式)。

    stamps: {集合指纹: datetime};无则按现在补本条集合指纹(兼容旧调用)。
    写失败只留痕不抛: 下次同集合会再发一次 = fail-open, 绝不因状态丢失而永久静默。
    """
    path = _frozen_missing_seen_path()
    now = datetime.now()
    stamps = dict(stamps or {})
    top_fp = _frozen_missing_set_fingerprint(keys)
    stamps[top_fp] = now
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        atomic_write_json(path, {
            "seen_keys": sorted(keys),
            "fingerprints": {
                fp: ts.strftime("%Y-%m-%d %H:%M:%S")
                for fp, ts in sorted(stamps.items()) if isinstance(ts, datetime)
            },
            "fingerprint": top_fp,
            "updated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        })
    except Exception as e:  # noqa: BLE001
        print(f"   ⚠ 冻结缺失告警集合状态写入失败({path}): {e}", file=sys.stderr)


def _frozen_input_identity(value):
    """已加载对象的规范 JSON 身份；不在归档时回读可能已更新的磁盘文件。"""
    import hashlib
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode("utf-8")).hexdigest()


def _frozen_missing_context(buy_rows, best_etf, freeze, signal_stats, latest_signal_date):
    """解析/就地补冻之前抓输入；取证失败只失去诊断，不影响防前视闸。"""
    context = {
        "hashes": {},
        "latest_signal_date": latest_signal_date or "unknown",
        "input_provenance": "loaded_objects_before_resolution; canonical_json_sha256",
        "input_scopes": {"freeze": "loaded freeze before in-memory additions",
                         "map": "resolved best_etf (not raw board_etf_map file)",
                         "signal": "effective buy_rows after registered orphan union; date/index_id/signal values",
                         "rating": "loaded signal_stats"},
        "input_counts": {},
    }
    for name, value in (("freeze", freeze), ("map", best_etf), ("signal", buy_rows), ("rating", signal_stats)):
        key = f"{name}_input_sha256"
        context["hashes"][key] = "unknown"
        context["input_counts"][name] = "unknown"
        try:
            context["input_counts"][name] = len(value)
            if name == "signal":
                # sqlite3.Row不直接交给JSON；只在取证副本按业务三列取值，不改原rows/顺序。
                value = [(r[0], r[1], r[2]) for r in value]
            context["hashes"][key] = _frozen_input_identity(value)
        except Exception as exc:
            print(f"   ⚠ 冻结输入取证失败({name}): {type(exc).__name__}", file=sys.stderr)
    return context


def _archive_frozen_missing_diagnostics(new_events, accepted_hit, context=None):
    """归档本次过滤快照; 不读业务库/冻结内容, 不覆盖已有诊断, 失败不拦通知。"""
    import hashlib
    import tempfile
    import uuid

    try:
        run_id = uuid.uuid4().hex
        missing = [f"{d}|{i}|{s}" for d, i, s in new_events]
        accepted = [f"{d}|{i}|{s}" for d, i, s in accepted_hit]
        # 只哈希当前小源码文件; 不是已加载字节码或当时业务输入的证明。
        code_hash = "unknown"
        try:
            with open(__file__, "rb") as source:
                code = source.read(1024 * 1024 + 1)
            if len(code) <= 1024 * 1024:
                code_hash = hashlib.sha256(code).hexdigest()
        except OSError:
            pass
        payload = {
            "schema_version": 1,
            "run_id": run_id,
            "pid": os.getpid(),
            "recorded_at": datetime.now().astimezone().isoformat(),
            "mode": {
                "entrypoint": "full_guard",
                "buy_price_basis": ("next_day_open" if KELLY_BUY_NEXTDAY
                                    else "signal_day_close"),
            },
            "freeze_path": os.path.realpath(_etf_freeze_path()),
            "metadata_count": len(missing),
            "filtered_missing": missing,
            "accepted_hit_count": len(accepted),
            "accepted_hits": accepted,
            "hashes": {
                "source_file_sha256_at_archive": code_hash,
                "filtered_missing_sha256": hashlib.sha256(
                    json.dumps(missing, ensure_ascii=False, separators=(",", ":"))
                    .encode("utf-8")).hexdigest(),
                "freeze_input_sha256": "unknown",
                "map_input_sha256": "unknown",
                "signal_input_sha256": "unknown",
            },
            "latest_signal_date": "unknown",
            "input_provenance": "guard_memory_snapshot; business input hashes unavailable",
        }
        if context is not None:
            payload["hashes"].update(context["hashes"])
            for name in ("latest_signal_date", "input_provenance", "input_scopes", "input_counts",
                         "freeze_persistence"):
                if name in context:
                    payload[name] = context[name]
        audit_dir = os.path.join(ROOT, "data", "audit", "frozen_missing")
        os.makedirs(audit_dir, exist_ok=True)
        path = os.path.join(audit_dir, f"{run_id}.json")
        # helper先完成fsync/原子写; 同分区link原子发布, EEXIST绝不替换旧文件。
        with tempfile.TemporaryDirectory(prefix=".pending-", dir=audit_dir) as staging:
            staged = os.path.join(staging, "diagnostic.json")
            atomic_write_json(staged, payload, mode=0o600)
            os.link(staged, path)
        print(f"   冻结缺失诊断已归档: {path}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 — 旁路取证失败不得吞真实告警
        print(f"   ⚠ 冻结缺失诊断归档失败: {type(exc).__name__}", file=sys.stderr)


def _alert_frozen_missing(events, context=None):
    """冻结表缺失历史信号事件告警(分级 + 已确认接受过滤)。events: {(date, index_id, signal), ...}。

    背景(2026-09-18 根治): 冻结分时点防御闸拒绝补冻历史信号(date < latest)后, 这些信号
    事件不写入冻结表, 若事件非空说明生产冻结流程有缺口(如 dev sync 后本机冻结表落后),
    通过 notify.py 提醒人工核查, 防止静默跳过导致回测缺信号。
    2026-09-24 分级(告警降噪 P1): >=FROZEN_MISSING_SEVERE_THRESHOLD(10) 个 = 批量历史事件,
    保持 SEVERE + 1h dedup 直发(真 P0 不降级); <10 个 = 单键漂移(读侧兜底已接住)。
    2026-10-28 降噪 ★4(c): <10 档**不再发任何邮件/单发**, 只写日志 + 并入当日 23:25 摘要
    (`notify.py --defer-digest`)。依据: 18 条台账里 15 条 <10(每日同型噪音)、3 条 ≥10 是真事件;
    阈值 10 保留不动(正常最大 8, +25% 余量)。
    2026-10-11 降噪(①): 先按 config/signal_kelly_frozen_missing_accepted.json 过滤掉
    已确认接受(跳过)的精确键事件(仅写日志); 只剩「表外新事件」才进入分级告警路径,
    全部命中接受表 ⇒ 不发任何通知(治根, 消除每日 report 噪音; 判别维度保留: 新事件照报)。
    2026-11-28 返修(审查 B2): accepted 只登记有双源证据的存量键, 不再用来静音「疑似晚到」
    的未证实事件; 降噪改由本函数内的「事件集合指纹」持久去重承担——同一表外事件集合报过
    一次后仅日志, 出现新键才再报(见 FROZEN_MISSING_SEEN_* 常量注释)。
    """
    accepted = _load_frozen_missing_accepted()
    accepted_hit, new_events = [], []
    for e in sorted(events):
        key = f"{e[0]}|{e[1]}|{e[2]}"
        (accepted_hit if key in accepted else new_events).append(e)
    if accepted_hit:
        _acc_sample = "; ".join(f"{d}|{i}|{s}" for d, i, s in accepted_hit[:5])
        print(f"   冻结缺失: {len(accepted_hit)} 个事件命中「已确认接受」登记表, 跳过告警(仅日志): "
              f"{_acc_sample}", file=sys.stderr)
    if not new_events:
        return
    # 2026-11-28 返修: 告警层「事件集合指纹」持久去重(替代把未证实事件登记进 accepted 静音)。
    current_keys = {f"{d}|{i}|{s}" for d, i, s in new_events}
    seen_keys, seen_times, seen_ok = _load_frozen_missing_seen()
    now = datetime.now()
    if seen_ok and current_keys <= seen_keys:
        fp = _frozen_missing_set_fingerprint(seen_keys)
        last = seen_times.get(fp)
        age = (now - last).total_seconds() if last is not None else None
        if age is not None and age <= FROZEN_MISSING_REREPORT_WINDOW:
            print(f"   冻结缺失: {len(current_keys)} 个表外事件均已在历史告警集合内"
                  f"(集合指纹 {fp[:16]}, 距上次实报 {age / 86400:.1f} 天), 跳过重复告警(仅日志)",
                  file=sys.stderr)
            return
        age_text = "无时间记录" if age is None else ("%.1f 天" % (age / 86400))
        print("   冻结缺失: 同集合距上次实报 %s > %.0f 天 ⇒ 周期重报一次"
              % (age_text, FROZEN_MISSING_REREPORT_WINDOW / 86400),
              file=sys.stderr)
    merged_keys = seen_keys | current_keys
    fingerprint = _frozen_missing_set_fingerprint(merged_keys)
    sorted_events = new_events
    n = len(sorted_events)
    _archive_frozen_missing_diagnostics(sorted_events, accepted_hit, context)
    sample = "; ".join(f"{d}|{i}|{s}" for d, i, s in sorted_events[:5])
    subject = f"[kelly] 冻结表缺失历史信号事件 {n} 个"
    body = (f"回测拒绝补冻历史信号事件 {n} 个(冻结分时点防御闸触发)。"
            f"冻结表缺失 {n} 个历史信号事件, 拒绝补冻已跳过, 请核查生产冻结流程。"
            f"样例: {sample}")
    # 2026-10-28 审查 F1: 改走 app/notify_hook.send_alert(与 history_audit 共用**单一** defer
    # fail-open 实现), 不再自己拼 notify.py 参数——原先直调 notify.py 且只打印 rc, 摘要未吸收
    # (ALERT_BUDGET_DISABLE / ALERT_DIGEST_DISABLE / 吸收失败)时条目会被静默丢掉。
    from app.notify_hook import DELIVERED_STATUSES, send_alert
    severe = n >= FROZEN_MISSING_SEVERE_THRESHOLD
    try:
        result = send_alert(
            subject, body,
            # 去重键 = 「事件集合指纹」(已告警键 ∪ 本次键)的 sha256 前 16 位; 集合变化 ⇒ 新键
            # ⇒ 新 dedup key ⇒ 必报。状态文件是主闸(持久), 这里 30 天窗口兜短期重复/状态写失败。
            dedup_key=f"signal_kelly_frozen_missing|{fingerprint[:16]}",
            dedup_window=FROZEN_MISSING_SET_DEDUP_WINDOW,
            # 大事件(批量历史暴露)保持 SEVERE 直发(真 P0 不降级);
            # 小缺口(<10)只进当日 23:25 摘要(--defer-digest, 由 schedule_monitor 批发)。
            # 依据: 台账 18 条逐条复核 = 15 条 <10(噪音) / 3 条 ≥10(11/12/14, 真 P0), 阈值 10 不动。
            severe=severe, from_prefix="[kelly]", feishu_group="alert",
            defer_digest=not severe,
            digest_category=None if severe else "kelly_frozen_missing",
        )
        delivery_status = getattr(result, "status", None)
        print(f"   ⚠ 冻结缺失告警 rc={result.rc} status={delivery_status} route={result.route} "
              f"({n} 个历史信号事件拒绝补冻, 集合指纹 {fingerprint[:16]}, "
              f"{'SEVERE' if severe else '仅进摘要'})",
              file=sys.stderr)
        if delivery_status in DELIVERED_STATUSES:
            # 只有 notify 真实结局为 sent/digested/suppressed 才记录:
            # rc==0 但 status=failed = 全渠道失败 ⇒ 不记, 下次同集合照常重告(2026-11-28 B1)。
            seen_times[fingerprint] = now
            _save_frozen_missing_seen(merged_keys, seen_times)
        else:
            print(f"   ⚠ 冻结缺失告警未真实投递(status={delivery_status}, rc={result.rc}), "
                  f"状态不记录, 下次同集合会再次告警", file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        print(f"   ⚠ 冻结缺失告警调用异常: {e}", file=sys.stderr)


# ── T2 入账源「冻结表优先」+ 孤儿买事件检测(2026-10-14, 默认关闭, 待用户拍板) ─────────
# 背景(docs/ops/trades-wipe-rootfix-20261014.md T2): 入账单笔事件只来自 signal_daily 现值表,
# 但该表每天全表 DELETE+重算(app/compute/signals.py store), 上游 index_daily 被整段重写后
# 重算吐不出原历史 buy 行 → 「冻结表里 frozen_at 齐全、次日价也齐」的事件却既不成账也不报孤儿。
# 实测: 10-12 有 6 条 buy 键(frozen_at=2026-10-12 16:38)在现值 signal_daily 全无。
# 冻结表是唯一固化保护(signal_kelly_etf_freeze.json), 故可作「事件曾存在」的权威补账源。
#
# ⚠️ 本改动触及**已上线入账口径**(§23.7 冻结契约 + §5.4⑥ 版本升级), **默认关闭**:
#   · 入账源改「冻结表优先」= env SIGNAL_KELLY_FREEZE_UNION=1 时才启用;
#   · 未经用户拍板**不得翻默认、不得改基准定义**;
#   · 新旧口径对比回测须先复现基准锚点(memory test-baseline-v112-anchor) ±0.1% 才可信。
# 孤儿检测(观测, 不改口径)默认只打印 + 落 stderr; 告警由 SIGNAL_KELLY_FREEZE_ORPHAN_ALERT=1 开启。
#
# #252(2026-10-16 用户拍板 A1+A4; T2 全局 union 仍不翻默认): 对已检出的孤儿批次做「一次性定向补账」——
#   入账侧 = config/signal_kelly_freeze_orphan_backfill.json 登记表, 只补登记键(见 _union_freeze_backfill_rows);
#   观测侧 = 登记表内的孤儿不再重复告警, 未登记的新孤儿照常报(见 _split_registered_orphans / _alert_freeze_orphans)。
#   登记表可随时删/清空回退到本改动前行为(§25 可逆)。
FREEZE_UNION_ENV = "SIGNAL_KELLY_FREEZE_UNION"
FREEZE_ORPHAN_ALERT_ENV = "SIGNAL_KELLY_FREEZE_ORPHAN_ALERT"

# ★4 告警降噪(2026-10-28): 孤儿买事件**按「新增条数」门控, 不按「累计条数」每轮照发**。
# 依据(docs/ops/alert-denoise-a4-research-20261028.md §3.2, 9 天云上真实流水):
#   累计 2→11→16→21→21→21→24 ⇒ 原始「n>=1 每轮发」= 7 条(其中 4 条数字完全一样 = 纯噪音);
#   delta>0 = 5 条(只降到 5 条/9 天, 达不到降噪目标)、delta>=5 = 3 条(达到目标, 且真故障日不丢)。
# 基线 = 「上次实际发出告警时的累计数」, 落状态文件(原子写), 与「每轮当前累计」相减得新增。
# 只在 FREEZE_ORPHAN_ALERT_ENV=1(告警开启)时才读写状态: 默认关闭的纯日志模式不落文件(不制造本地脏产物)。
FREEZE_ORPHAN_GROWTH_THRESHOLD = 5
FREEZE_ORPHAN_STATE_ENV = "SIGNAL_KELLY_FREEZE_ORPHAN_STATE"
FREEZE_ORPHAN_STATE_PATH = os.path.join(
    ROOT, "data", "alerts", "kelly_freeze_orphan_state.json")

# #252 A1 定向补账登记表(2026-10-16 用户拍板「一次性定向补孤儿买事件, 不动全局入账源」):
# 只把本表列出的孤儿买事件并进买信号集合(引擎入账侧), **不改 signal_daily**(下一次全表重算仍会抹)= 治标不动源;
# **不翻 T2 全局 union 默认**(FREEZE_UNION_ENV 保持关闭)。
# 生成器 = scripts/trades_orphan_backfill.py --registry-out(单一格式来源, 防第二份实现漂移 §5.4⑦);
# 台账 / 重生成 / 回滚 = docs/ops/252-freeze-orphan-backfill-20261016.md。
# fail-safe: 表缺失 / 损坏 / 格式异常 ⇒ 空集(= 改动前现行为: 不补账、不吞告警)。
FREEZE_BACKFILL_REGISTRY_PATH = os.path.join(
    ROOT, "config", "signal_kelly_freeze_orphan_backfill.json")


def _freeze_buy_keys(freeze):
    """从冻结表键(格式 date|index_id|signal)筛出买类事件 set[(date,index_id,signal)]。"""
    out = set()
    for k in freeze:
        parts = k.split("|")
        if len(parts) != 3:
            continue
        d, iid, sig = parts
        if sig in BUY_SIGNALS:
            out.add((d, iid, sig))
    return out


def _detect_freeze_orphan_buy_events(freeze, present_di):
    """检出「冻结表有买类键, 但现值 signal_daily 该 (date,index_id) 已无任何行」的孤儿事件。

    判据刻意用 (date,index_id) **整行缺失**(而非精确三元组缺失): 信号类型漂移(buy→sell/buy_aux)
    会让精确键失配但行仍在(_freeze_fallback 已接住), 那不是孤儿; 只有整行消失才是
    「重算抹除历史行」的症状。present_di = 现值表全部 (date,index_id) 集合。
    2026-11-30: universe_rules.yaml `structural_exit` 指数(用户拍板移出信号宇宙)的冻结键
    **不报孤儿**——其行消失是停采/停产信号的预期结果, 不是历史行被抹; 其余指数照常检测。
    返回 sorted list[(date,index_id,signal)]。
    """
    fk = _freeze_buy_keys(freeze)
    exits = _structural_exit_ids()
    return sorted((d, i, s) for (d, i, s) in fk
                  if (d, i) not in present_di and i not in exits)


def _load_freeze_backfill_registry():
    """读 #252 定向补账登记表 -> set["date|index_id|signal"]。

    失败 / 缺失 / 损坏一律返回空集(fail-safe: 空集 = 不补账 = 改动前现行为, 绝不静默造账)。
    """
    try:
        with open(FREEZE_BACKFILL_REGISTRY_PATH, encoding="utf-8") as f:
            data = json.load(f)
        raw = data.get("keys") if isinstance(data, dict) else None
        if not isinstance(raw, list):
            return set()          # 形状不对(如 keys 写成字符串 ⇒ 逐字符迭代出垃圾键)一律当空表
        return {str(k) for k in raw}
    except (OSError, json.JSONDecodeError, AttributeError, TypeError):
        return set()


def _freeze_key_of(row):
    """(date, index_id, signal) -> 冻结表键串 "date|index_id|signal"。"""
    return f"{row[0]}|{row[1]}|{row[2]}"


def _split_registered_orphans(orphans, registry_keys):
    """按补账登记表把孤儿拆成 (未登记, 已登记条数)。

    未登记 = 真·新损伤(照常告警, 判别维度保留); 已登记 = 已在补账范围(降噪: 登记即已处置,
    不再每日重复报同一批)。孤儿本体不会因补账而从 DB 消失, 不拆就会天天报同一批(§告警降噪: 保留真故障判别维度)。
    """
    unreg = [o for o in orphans if _freeze_key_of(o) not in registry_keys]
    return unreg, len(orphans) - len(unreg)


def _union_freeze_backfill_rows(buy_rows, freeze, registry_keys, present_di):
    """#252 定向补账: 只把登记表里列出、且冻结表仍在、且现值表整行仍缺失的买事件并进买信号集合。

    两道护栏保证「定向」不越界(= 与 T2 全局 union 的区别):
      ① 登记键必须仍在冻结表里(冻结表 = 事件曾存在的权威证据, 单一事实源);
      ② 只在 (date, index_id) **整行仍缺失**时补 —— 行还在(信号类型漂移)的事件由读侧 _freeze_fallback
         接住, 再补一次就是重复计数。
    """
    if not registry_keys:
        return buy_rows
    seen = {(r[0], r[1], r[2]) for r in buy_rows}
    extra = sorted(
        t for t in _freeze_buy_keys(freeze)
        if _freeze_key_of(t) in registry_keys and t not in seen and (t[0], t[1]) not in present_di
    )
    if not extra:
        return buy_rows
    sample = "; ".join(_freeze_key_of(t) for t in extra[:5])
    print(f"   [#252 定向补账] 冻结表补入登记表内未成账买事件 {len(extra)} 条(样例: {sample})")
    merged = [(r[0], r[1], r[2]) for r in buy_rows] + extra
    merged.sort(key=lambda r: (r[0], r[1], r[2]))
    return merged


def _freeze_orphan_state_path():
    """孤儿基线状态文件路径(env 可覆盖, 测试/演练指到临时文件用)。"""
    return os.environ.get(FREEZE_ORPHAN_STATE_ENV) or FREEZE_ORPHAN_STATE_PATH


def _load_freeze_orphan_reported_n():
    """读「上次实际发出告警时的孤儿累计数」。缺失/损坏/形状不对 ⇒ None(= 无基线)。

    返回 None 时调用方 fail-open(照发一次并写入基线): 宁可多发一条, 也不因状态文件丢失
    而永久静默(告警降噪的前提是「真故障不丢」)。
    """
    try:
        with open(_freeze_orphan_state_path(), encoding="utf-8") as f:
            data = json.load(f)
        n = data.get("reported_n") if isinstance(data, dict) else None
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:
            return None
        return n
    except (OSError, json.JSONDecodeError, AttributeError, TypeError):
        return None


def _save_freeze_orphan_reported_n(n):
    """写基线(原子写, 参考 memory `atomic-write-data-artifacts`)。写失败只留痕不抛。"""
    path = _freeze_orphan_state_path()
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        atomic_write_json(path, {
            "reported_n": int(n),
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        })
    except Exception as e:  # noqa: BLE001
        print(f"   ⚠ 冻结孤儿告警基线写入失败({path}): {e}", file=sys.stderr)


def _freeze_orphan_delta(n, prev_n):
    """新增条数 = 当前累计 n - 上次告警时累计 prev_n; 无基线(None)⇒ 视作全部新增(fail-open)。"""
    return n if prev_n is None else n - prev_n


def _alert_freeze_orphans(orphans, handled_n=0):
    """孤儿买事件告警(默认不告警, 由 SIGNAL_KELLY_FREEZE_ORPHAN_ALERT=1 开启)。

    这些事件在冻结表有固化记录(frozen_at 齐全)却已从 signal_daily 现值表消失 = 历史行被
    重算抹除的直接证据。默认只打印(stderr)避免首跑制造告警风暴, 由主控/用户评估规模后开启。
    handled_n: 已登记 #252 定向补账的条数(调用方已从 orphans 里剔除), 只用于日志可读性。

    ★4(2026-10-28 告警降噪): 开启告警时**只按新增门控**——累计数较「上次实际告警时的累计」
    增长 `FREEZE_ORPHAN_GROWTH_THRESHOLD` 条及以上才发; 增量不足只写 stderr 不打扰人。
    累计下降(孤儿被修复/消解)时基线跟随下调到当前值, 免得旧高基线长期压住后续新孤儿;
    孤儿归零时基线归零。发送失败不更新基线(下一轮还会重试, 不静默丢掉真故障)。
    """
    n = len(orphans)
    alert_on = os.environ.get(FREEZE_ORPHAN_ALERT_ENV, "0") == "1"
    if n == 0:
        if handled_n:
            print(f"   冻结表孤儿买事件: 共 {handled_n} 条, 全在 #252 补账登记表内(已处置, 不告警)",
                  file=sys.stderr)
        if alert_on and _load_freeze_orphan_reported_n():
            _save_freeze_orphan_reported_n(0)   # 孤儿全消 ⇒ 基线归零, 下次从 0 重新累计
        return
    sample = "; ".join(f"{d}|{i}|{s}" for d, i, s in orphans[:8])
    msg = (f"   冻结表孤儿买事件(未登记): 累计 {n} 条(冻结表有键、现值 signal_daily 无对应行)。"
           f"样例: {sample}")
    if handled_n:
        msg += f"(另有 {handled_n} 条已在 #252 补账登记表内, 跳过)"
    print(msg, file=sys.stderr)
    if not alert_on:
        print(f"   (未告警: 设 {FREEZE_ORPHAN_ALERT_ENV}=1 开启)", file=sys.stderr)
        return
    prev_n = _load_freeze_orphan_reported_n()
    delta = _freeze_orphan_delta(n, prev_n)
    if delta < 0:
        # 孤儿被修复/消解: 基线跟随下调(不发告警), 保留「从当前水位再长 5 条才报」的灵敏度
        _save_freeze_orphan_reported_n(n)
        print(f"   (未告警: 累计由 {prev_n} 降到 {n}, 基线已下调)", file=sys.stderr)
        return
    if delta < FREEZE_ORPHAN_GROWTH_THRESHOLD:
        basis = "无历史基线" if prev_n is None else f"上次告警时 {prev_n} 条"
        print(f"   (未告警: 新增 {delta} 条 < 阈值 {FREEZE_ORPHAN_GROWTH_THRESHOLD}, "
              f"{basis}; 累计 {n} 条)", file=sys.stderr)
        return
    basis = "首次告警(无历史基线, fail-open 照发)" if prev_n is None else f"上次告警时 {prev_n} 条"
    try:
        r = subprocess.run(
            [sys.executable, os.path.join(SCRIPT_DIR, "notify.py"),
             f"[kelly] 冻结表新增孤儿买事件 {delta} 条(累计 {n} 条)",
             f"冻结表已固化但已从 signal_daily 现值表消失、且不在 #252 补账登记表内的买类事件"
             f"新增 {delta} 条(累计 {n} 条; {basis})"
             f"(历史行被重算抹除的直接证据, docs/ops/trades-wipe-rootfix-20261014.md)。样例: {sample}",
             "--from-prefix", "[kelly]", "--feishu-group", "alert",
             # #321 出口分层(2026-10-28): 孤儿买是**例行数据完整性提示**(同根因首报已由
             # critical 的 [历史行改写] signal_daily 覆盖), 每天 1 条进告警群 = 纯噪音。
             # --digest-only ⇒ 并入当日 23:25 摘要(report 群 + 邮件, reason=routine_digest_only),
             # 正文明细照常展开; 摘要链路不可用 ⇒ fail-open 直发 alert 群(不吞)。
             # --feishu-group alert 仍保留: 它是吸收块的前置条件(只对告警群生效),
             # 也是 fail-open 时的落点, 不代表常态真的进 alert 群。
             "--digest-only",
             "--dedup-key", "kelly_freeze_orphan_buy", "--dedup-window", "86400"],
            capture_output=True, text=True, timeout=60,
        )
    except Exception as e:  # noqa: BLE001
        print(f"   ⚠ 冻结孤儿告警调用异常: {e}", file=sys.stderr)
        return
    if r.returncode != 0:
        tail = (((r.stderr or "") + " " + (r.stdout or "")).strip())[-200:]
        print(f"   ⚠ 冻结孤儿告警发送失败 rc={r.returncode} {tail}(基线不更新, 下轮重试)",
              file=sys.stderr)
        return
    # 只在真发出去(或已并入当日摘要, notify 对 digested 同样返回 rc=0)之后才抬高基线。
    # 「并入摘要」= 已交付(23:25 一条出线), 与直发同属处置完毕, 不重试防刷 buffer。
    _save_freeze_orphan_reported_n(n)


def _union_freeze_buy_rows(buy_rows, freeze):
    """把冻结表里买类事件并进买信号集合(T2「冻结表优先」, 默认关闭)。去重 + 稳定排序。"""
    seen = {(r[0], r[1], r[2]) for r in buy_rows}
    extra = sorted(_freeze_buy_keys(freeze) - seen)
    if not extra:
        return buy_rows
    print(f"   [T2 freeze-union] 冻结表补入 signal_daily 未含的买类事件 {len(extra)} 条")
    merged = [(r[0], r[1], r[2]) for r in buy_rows] + extra
    merged.sort(key=lambda r: (r[0], r[1], r[2]))
    return merged


# ── 宇宙感知剪枝(v1.1.7 实施批, 2026-08-24 用户拍板) ─────────────────────────
# 背景: 冻结固化机制(#58)对已固化信号事件直接返回冻结 ETF, 绕过当前宇宙判定——
# board_etf_map 已把 bj50(北证50) 等改为空数组(显式不收录, build_board_etf_map.py 不留兜底),
# 但 20260813 中间版 map 时代固化的 72 个 bj50 键仍从冻结路径穿透入样, trades 残留
# 41 笔底层交易 / 1476 展示行(has_track 卡每卡 41 笔)。
# 修复: 解析前先查 config/universe_rules.yaml excluded_categories 排除声明(§23.6 单一事实源,
# 禁止硬编码任何指数 id 字面量), 命中即视为无效不入样, 返回 (None, False) 与
# "map 无此 key" 路径同语义; 新信号与已冻结信号一视同仁(冻结值不得穿透排除类别)。
# 铁律: freeze 文件本体不动(只读旁路, 不删不改键), 剪枝发生在读取侧。
# 影响面佐证: docs/kelly/analysis/bj50-residue-pruning-impact-20260824.md
# (NEW14 默认组合 +0.26% 且堵「过滤真空日垫底替补」洞; 2011-2024 十四年零变化)。

_PRUNED_UNIVERSE_N = 0     # 剪枝计数(调用级: needed_etfs 扫描 / save 前固化循环 / 分类循环三处各扫一遍, 全量跑下≈事件数×3)
_EXCLUDED_MATCHERS_CACHE = None
# 冻结表缺失事件清单(2026-09-18 根治「冻结分时点漂移」): 回测首次碰到历史信号(date < latest)
# 但冻结表无值(dev sync 拉新 DB 后本机冻结表停在旧日期)时, 拒绝就地补冻并记入本清单,
# 结尾据此 --severe 告警; 用 set 防去重(needed_etfs 收集与分类循环各扫一遍会重复记同一事件)。
_FROZEN_MISSING_EVENTS = set()


def _excluded_matchers():
    """读 config/universe_rules.yaml excluded_categories, 返回 ((name, mode, patterns), ...) 缓存版。

    fail-closed(§23.11 绝不静默): 配置文件缺失/不可达时直接 raise, 拒绝在未知宇宙下回测——
    若静默跳过剪枝(fail-open), 排除类别冻结值将无声穿透入样, 产物带脏样本且无人察觉。
    """
    global _EXCLUDED_MATCHERS_CACHE
    if _EXCLUDED_MATCHERS_CACHE is None:
        cfg_path = os.path.join(ROOT, "config", "universe_rules.yaml")
        if not os.path.exists(cfg_path):
            raise FileNotFoundError(
                f"排除规则缺失: {cfg_path} 未找到 —— universe_rules.yaml 是入样宇宙单一事实源(§23.6), "
                "拒绝在未知宇宙下回测(signal_kelly_backtest.py); 请先恢复该文件再重跑")
        matchers = []
        with open(cfg_path, encoding="utf-8") as f:
            rules = yaml.safe_load(f) or {}
        for cat in rules.get("excluded_categories") or []:
            m = cat.get("match")
            pats = (m,) if isinstance(m, str) else tuple(m or ())
            matchers.append((cat.get("name", "?"), cat.get("mode", "?"), pats))
        _EXCLUDED_MATCHERS_CACHE = tuple(matchers)
    return _EXCLUDED_MATCHERS_CACHE


def _iid_in_excluded_category(iid):
    """index_id 是否命中排除类别(匹配口径与 check_universe_alignment._match_any 一致: 前缀或全等)。"""
    for _name, _mode, pats in _excluded_matchers():
        if any(iid.startswith(p) or iid == p for p in pats):
            return True
    return False


_STRUCTURAL_EXIT_CACHE = None


def _structural_exit_ids():
    """读 config/universe_rules.yaml 中 `structural_exit: true` 的字面 index_id 集(缓存)。

    2026-11-30 起: 结构性移出信号宇宙的指数(目前 csi_000813 细分化工)会随 signals.compute
    停采而让 signal_daily 历史行在下一轮全表重算消失 —— 这是**用户拍板的预期行为**, 不是
    「历史行被抹」真故障。`_detect_freeze_orphan_buy_events` 需据此豁免其冻结表残留键,
    否则每天报一批假孤儿噪声; 其余指数(含债类/情绪等排除类别)照常检测, 真故障判别维度不降。

    fail-open: 配置读不到/解析失败 ⇒ 空集(不豁免, 孤儿照常报), 绝不因配置问题静默吞告警。
    """
    global _STRUCTURAL_EXIT_CACHE
    if _STRUCTURAL_EXIT_CACHE is None:
        out = set()
        try:
            cfg_path = os.path.join(ROOT, "config", "universe_rules.yaml")
            with open(cfg_path, encoding="utf-8") as f:
                rules = yaml.safe_load(f) or {}
            for cat in rules.get("excluded_categories") or []:
                if not cat.get("structural_exit"):
                    continue
                m = cat.get("match")
                if isinstance(m, str) and m:
                    out.add(m)
        except Exception as e:  # noqa: BLE001  配置问题不改变告警判别(fail-open)
            print(f"   ⚠ structural_exit 读取失败({type(e).__name__}: {e}), 孤儿检测不做结构性移出豁免",
                  file=sys.stderr)
            out = set()
        _STRUCTURAL_EXIT_CACHE = frozenset(out)
    return _STRUCTURAL_EXIT_CACHE


def _resolve_etf(date, iid, sig, best_etf, freeze, latest_signal_date=None):
    """解析某信号事件 (date,index_id,signal) 匹配的 ETF。

    - 宇宙感知剪枝(v1.1.7): 该指数命中 config/universe_rules.yaml 排除类别(债/情绪/
      全球商品利率/港股行业/空数组)→视为无效不入样, 返回 (None, False)(与 "map 无此 key"
      同语义); 冻结值也不得穿透排除类别(freeze 文件本体不动, 读取侧剪枝)。
    - 若该信号事件已在冻结查找表: 返回冻结的 ETF 值(历史成交固化, 不再随当前 best 变更)。
    - 若未冻结(新信号): 仅在 `date == latest_signal_date`(当天盘后新信号)时用当前 best ETF
      就地冻结; 历史信号(date < latest_signal_date)缺失冻结值(dev sync 拉新 DB 后本机冻结表
      停在旧日期, 回测首次碰到 9-14~9-17 历史信号)→ 拒绝用今天 map 重冻(否则冻结分随
      本机 board_etf_map 漂移, 2026-09-18 根治), 记入 _FROZEN_MISSING_EVENTS 结尾 --severe 告警,
      返回 (None, False)。
    返回 (etf_dict, is_frozen)。best_etf 无此指数时返回 (None, False)。
    """
    global _PRUNED_UNIVERSE_N, _FROZEN_MISSING_EVENTS
    if _iid_in_excluded_category(iid):
        _PRUNED_UNIVERSE_N += 1
        return None, False
    key = _signal_key(date, iid, sig)
    frozen = freeze.get(key)
    if frozen is not None:
        if date == latest_signal_date:
            capture_event("freeze_resolution", key=key, state="exact", latest_signal_date=latest_signal_date)
        return frozen, True
    # 信号类型漂移兜底(2026-09-22 根治): 精确键(date|index|signal)缺失时, 若该 (date, index)
    # 在冻结表有其他 signal 变体(如现值 buy_aux 但冻结时是 buy), 按 _SIG_RANK 取最高者返回——
    # 仍返回「信号发生时点」固化的冻结 ETF 值, 不回退当前 board_etf_map(防前视不破);
    # 真缺失((date,index) 从没冻结过)不受影响, 仍走下方防御闸拒绝补冻 + 告警。
    fb = _freeze_fallback(freeze, date, iid)
    if fb is not None:
        if date == latest_signal_date:
            capture_event("freeze_resolution", key=key, state="fallback", latest_signal_date=latest_signal_date)
        return fb, True
    be = best_etf.get(iid)
    if not be:
        return None, False
    # 冻结分时点漂移防御(2026-09-18): 历史信号(date < latest_signal_date)未冻结 → 拒绝补冻。
    # 位置: 在 be 判定之后——best_etf 本就没有该指数(如 track_score=None 被过滤的新指数)时,
    # 直接返回 (None, False) 不计异常; 只有「有 ETF 可补冻但该信号日已过」才拒绝补冻记异常。
    # YYYYMMDD 字符串字典序比较即数值序, 勿转 datetime。
    if latest_signal_date is not None and date < latest_signal_date:
        capture_event("freeze_resolution", key=key, state="historical_missing", latest_signal_date=latest_signal_date)
        _FROZEN_MISSING_EVENTS.add((date, iid, sig))
        return None, False
    # 冻结当前 best(补充 frozen_at 时间戳便于审计)
    entry = dict(be)
    from datetime import datetime as _dt
    entry["frozen_at"] = _dt.now().strftime("%Y-%m-%d %H:%M")
    freeze[key] = entry
    capture_event("freeze_resolution", key=key, state="created_in_memory", latest_signal_date=latest_signal_date)
    return entry, False


def _load_market_map():
    """读 config/indicators.yaml -> {index_id: market}。

    用于按指数大类(mkt_a/hk/global/industry/concept)重新分桶。
    """
    cfg_path = os.path.join(ROOT, "config", "indicators.yaml")
    if not os.path.exists(cfg_path):
        raise FileNotFoundError(f"indicators.yaml 未找到: {cfg_path}")
    with open(cfg_path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    market_map = {}
    for item in (cfg or {}).get("indices", []):
        iid = item.get("id")
        market = item.get("market")
        if iid and market:
            market_map[iid] = market
    return market_map


def _load_market_state(conn):
    """加载沪深300日频, 计算 MA60, 返回 (state, dates)。

    state: {date: True(多头 close>MA60)/False(空头)}; dates: 排序日期列表(供 bisect)。
    无 hs300 数据时返回 ({}, []), _is_market_bull 保守返回 True(不过滤)。
    """
    rows = conn.execute(
        "SELECT date, close FROM index_daily WHERE index_id='hs300' "
        "AND close IS NOT NULL ORDER BY date"
    ).fetchall()
    if not rows:
        print("  ⚠ hs300 数据为空, 大盘择时过滤不生效", file=sys.stderr)
        return {}, []
    dates = [r[0] for r in rows]
    closes = [r[1] for r in rows]
    ma_window = MARKET_FILTER_MA_WINDOW
    state = {}
    for i in range(ma_window - 1, len(dates)):
        ma = sum(closes[i - ma_window + 1 : i + 1]) / ma_window
        state[dates[i]] = closes[i] > ma
    return state, dates


def _load_market_tiers(conn, index_id='hs300'):
    """指定指数(index_id, 默认 hs300)四档大盘状态(与 app/queries.py 同口径算法)。
    返回 {date: tier_str} (tier_str ∈ {"牛市·主升","上升期","下降期","熊市·主跌"})；
    无数据返回 {}。仅注入 trade 供前端判定用, 不参与回测过滤本身
    (过滤由前端 lab.js _kellyPassesFadeFilters 对 trade 数据重算)。
    """
    rows = conn.execute(
        "SELECT date, close FROM index_daily WHERE index_id=? "
        "AND close IS NOT NULL ORDER BY date", (index_id,)
    ).fetchall()
    if not rows:
        return {}
    dates = [r[0] for r in rows]
    closes = [r[1] for r in rows]
    n = len(dates)

    def _ma(w, i):
        if i < w - 1:
            return None
        return sum(closes[i - w + 1: i + 1]) / w

    tiers = {}
    for i in range(200 - 1, n):
        c = closes[i]
        m20, m60, m120, m200 = _ma(20, i), _ma(60, i), _ma(120, i), _ma(200, i)
        if None in (m20, m60, m120, m200):
            continue
        bull = m20 > m60 > m120
        bear = m20 < m60 < m120
        if c > m200 and bull:
            tier = "牛市·主升"
        elif c > m200:
            tier = "上升期"
        elif c < m200 and bear:
            tier = "熊市·主跌"
        elif c < m200:
            tier = "下降期"
        else:
            tier = "上升期"
        tiers[dates[i]] = tier
    return tiers


def _market_tier_at(signal_date, market_tiers, market_dates):
    """<= 信号日最近的四档 tier_str；无状态返回 ""(前端视为不过滤)。"""
    if not market_tiers:
        return ""
    idx = bisect.bisect_right(market_dates, signal_date) - 1
    while idx >= 0:
        d = market_dates[idx]
        if d in market_tiers:
            return market_tiers[d]
        idx -= 1
    return ""


def _is_market_bull(signal_date, market_state, market_dates):
    """判断信号日的大盘状态。查找 <= signal_date 的最近有 MA60 状态的交易日。

    无数据时返回 True(保守不过滤)。
    """
    if not market_state:
        return True
    idx = bisect.bisect_right(market_dates, signal_date) - 1
    while idx >= 0:
        d = market_dates[idx]
        if d in market_state:
            return market_state[d]
        idx -= 1
    return True


def _build_best_etf(etf_map):
    """每指数取 track_score 最高的 ETF 作为该信号匹配 ETF。

    返回 {index_id: {"code": etf_code, "track_tier": tier}}。
    无 track_score 的指数不纳入(调用方跳过)。
    """
    best = {}
    for iid, cands in etf_map.items():
        if iid == "_meta" or not isinstance(cands, list):
            continue
        scored = [c for c in cands if c.get("track_score") is not None]
        if not scored:
            continue
        top = max(scored, key=lambda c: c["track_score"])
        best[iid] = {"code": top["code"], "track_tier": top.get("track_tier", "none"),
                     "name": top.get("name", ""),
                     "track_score": top.get("track_score"),
                     "match_method": top.get("match_method"),
                     "track_low_confidence": top.get("track_low_confidence")}
    return best


def _get_etf_db_path():
    """ETF DB 路径: 优先 trade-data/data/etf_national_team.db(主库), 回退 trade/data/。"""
    main = os.path.join(os.path.dirname(ROOT), "trade-data", "data", "etf_national_team.db")
    if os.path.exists(main):
        return main
    return os.path.join(ROOT, "data", "etf_national_team.db")


def _etf_daily_today_ready(min_coverage=0.95):
    """检查 etf_daily 全局最新数据日(MAX(date))是否真实就绪。

    生产时序衔接缺陷(2026-09-08): 17:50 O1 export 主档回测早于 etf_daily 当日真实 close 落库,
    吃到盘中占位假数据(accum_nav=1.5/open=1.49/close=NULL/etf_name=etf_code 全同值) →
    伪跳空规则(|gap|>20%)整笔剔除当日信号。见 docs/kelly/analysis/main-backtest-etf-daily-ready-gate-20260908.md。

    就绪标准: 当日真实 close(close IS NOT NULL 且 etf_name<>etf_code, 与 check_data_gap_alerts
    NAV_REAL_WHERE 同标准)行数 / 当日总行数 >= min_coverage。盘中占位常态(etf_name=etf_code 哨兵行)
    不计入, 避免认可假数据。

    Args:
        min_coverage: 最小覆盖率(默认 0.95)。
    Returns:
        (ready, max_date, coverage): ready=是否就绪, max_date=最新数据日(YYYYMMDD), coverage=真实 close 覆盖率。
    """
    db_path = _get_etf_db_path()
    if not os.path.exists(db_path):
        return False, "", 0.0
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        row = conn.execute("SELECT MAX(date) FROM etf_daily").fetchone()
        max_date = str(row[0] or "") if row else ""
        if not max_date:
            return False, "", 0.0
        total = conn.execute("SELECT COUNT(*) FROM etf_daily WHERE date=?", (max_date,)).fetchone()[0]
        if total == 0:
            return False, max_date, 0.0
        closed = conn.execute(
            "SELECT COUNT(*) FROM etf_daily WHERE date=? AND close IS NOT NULL AND etf_name <> etf_code",
            (max_date,),
        ).fetchone()[0]
        cov = closed / total
        return (cov >= min_coverage), max_date, cov
    finally:
        conn.close()


def _batch_load_etf_prices(etf_codes):
    """批量加载 ETF 价格(accum_nav + 原始 open/close), 供次日开盘买入口径(gap 换算)使用。

    单次 SQL 查询所有需要的 ETF, 比 per-ETF 查询快 ~100x。
    """
    if not etf_codes:
        return {}, {}, {}, {}

    db_path = _get_etf_db_path()
    if not os.path.exists(db_path):
        print(f"  ⚠ ETF DB 不存在: {db_path}", file=sys.stderr)
        return {}, {}, {}, {}

    nav_map = {c: {} for c in etf_codes}
    open_map = {c: {} for c in etf_codes}
    close_map = {c: {} for c in etf_codes}
    sorted_dates = {c: [] for c in etf_codes}
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        # 分批查(SQLite IN 占位符上限 999)
        codes = list(etf_codes)
        batch_size = 500
        for i in range(0, len(codes), batch_size):
            batch = codes[i:i + batch_size]
            placeholders = ",".join("?" * len(batch))
            rows = conn.execute(
                f"SELECT etf_code, date, accum_nav, open, close FROM etf_daily "
                f"WHERE etf_code IN ({placeholders}) AND accum_nav IS NOT NULL "
                f"AND etf_name <> etf_code "  # 排除盘中占位假数据行(与 check_data_gap_alerts.NAV_REAL_WHERE 同标准)
                f"ORDER BY etf_code, date",
                batch,
            ).fetchall()
            capture_sql_rows(conn, "etf_daily", rows, query_scope={"codes": sorted(batch), "columns": ["etf_code", "date", "accum_nav", "open", "close"]})
            for code, date, nav, op, cl in rows:
                nav_map[code][date] = nav
                if op is not None:
                    open_map[code][date] = op
                if cl is not None:
                    close_map[code][date] = cl
    finally:
        conn.close()

    # 预排序日期列表(供 bisect 查找, 基于有 accum_nav 的交易日)
    for code in etf_codes:
        sorted_dates[code] = sorted(nav_map[code].keys())

    return nav_map, open_map, close_map, sorted_dates


# ── 回测 ──────────────────────────────────────────────────────────────────────

def _next_trading_day(signal_date, sorted_dates_list):
    """返回 signal_date 之后第一个交易日(次日开盘定价用)。无则返回 None。"""
    idx = bisect.bisect_right(sorted_dates_list, signal_date)
    if idx < len(sorted_dates_list):
        return sorted_dates_list[idx]
    return None


def _normalize_date_str(v):
    """把 pandas Timestamp/datetime.date/np.datetime64/str 统一成 YYYYMMDD; 无法解析返回 None。

    实测 fund_etf_spot_em「数据日期」= Timestamp('2026-09-18 00:00:00') → str() 形如
    '2026-09-18 00:00:00'; numpy datetime64 可能是 '2026-09-18T00:00:00'。两分隔符都处理。
    """
    if v is None:
        return None
    s = str(v).strip()
    if not s or s.lower() in ("nan", "nat", "none"):
        return None
    s = s.split(" ")[0].split("T")[0].replace("-", "")
    if len(s) == 8 and s.isdigit():
        return s
    return None


def _verify_spot_data_date(df, expect_date):
    """fund_etf_spot_em「数据日期」新鲜度校验(fail-closed, F4)。

    要求数据日期 == expect_date(YYYYMMDD); 陈旧(或超前)快照抛 RuntimeError 拒用, 不照算旧价
    (防 9:26 误剔真实跳空)。**本函数语义未变(仍是 fail-closed 校验器)**;变的是调用方
    `_fetch_intraday_open_prices`(2026-10-10 #246 B4-1(ii)):捕获本异常后**不再整批拒用**,
    而是把整批标的并入「实时兜底优先」(腾讯/新浪即时行情自带日期字段[30] 作当日性锚, 比陈旧
    快照更新鲜), 兜底也拿不到才算取不到 → 走多轮退避重试 → 仍失败才跳过本轮 + severe 告警。
    注: 兜底源(新浪/腾讯)各自带日期字段且为实时快照接口, 陈旧风险低;旧注释「16 前缀 LOF
    兜底源无日期字段、主源陈旧时不到 LOF 兜底」已随 B4-1(ii) 作废——现在**全部 missing
    (不限 16 前缀)走同一套 HTTP 兜底**。
    """
    if "数据日期" not in df.columns:
        raise RuntimeError("fund_etf_spot_em 缺「数据日期」列, 无法校验数据新鲜度(拒用)")
    s = None
    for v in df["数据日期"].tolist():
        s = _normalize_date_str(v)
        if s:
            break
    if not s:
        raise RuntimeError("fund_etf_spot_em「数据日期」全空/无法解析, 无法校验数据新鲜度(拒用)")
    if s != expect_date:
        tag = "陈旧" if s < expect_date else "超前"
        raise RuntimeError(
            f"fund_etf_spot_em 数据日期={s} != 执行日 {expect_date}({tag}快照), "
            f"拒用旧价(fail-closed, 走就绪重试)"
        )
    return s


def _unpriced_subsets(missing_keys, zero_volume_codes):
    """未定价码拆分(#254 接口补丁, 冻结): 返回 (unpriced_codes, unpriced_zero_volume_codes)。

    - unpriced_codes = 本期**全部未定价**、未计入买价基准的代码(零成交类 + 取不到类, 含容忍带内放行的);
    - unpriced_zero_volume_codes = 其中可证实「09:40 前零成交」(class=zero_volume)的**子集**。
    不变式: unpriced_zero_volume_codes ⊆ unpriced_codes(前端在该子集缺失/为空时退回中性措辞)。
    """
    miss = sorted(set(str(c) for c in missing_keys))
    zv = set(str(c) for c in zero_volume_codes)
    return miss, [c for c in miss if c in zv]


def _fetch_intraday_open_prices(codes, expect_date=None):
    """盘中(9:40)拉 akshare 真实开盘价, 返回 {etf_code: open_price}。

    技术修正(2026-09-08 前置实测): 设计报告 §6/§3 字面写 fund_etf_fund_daily_em 作开盘价源,
    但该源只有「市价」列无「开盘价」; 实测 fund_etf_spot_em(同为东财源, build_board_etf_map.py /
    gen_etf_index_map.py 已在用) 37 列含「开盘价」且返回真实当日开盘价(516660=0.937 /
    510300=4.638 / 159920=1.483, 数据日期=2026-09-08), 故以 fund_etf_spot_em 为数据就绪闸判定源。

    双源兜底(2026-09-18 起 16 LOF, 2026-09-23 泛化到全部 15/16 前缀): fund_etf_spot_em 覆盖
    15 前缀场内 ETF, 16 前缀 LOF(如 160717 嘉实H股 QDII-LOF) 不在该源; 2026-09-23 东财
    push2 家族封禁(HTTP 000 连续 6h+, 本机+云上双地实测)致主源整体拉取失败 → 泛化双源兜底到
    全部 15/16 前缀 target。此类目标从 fund_etf_spot_em 取不到/主源抛异常时, 直连腾讯/新浪
    行情接口取今开价(腾讯 split('~')[5]=今开/时间戳[30] 作当日性锚, 新浪 split(',')[1]=今开/
    日期字段[30] 作当日性锚, 见 _fetch_intraday_open_via_http)。fund_lof_spot_em 曾作兜底但
    2026-09-18 云上实测 4 连 RemoteDisconnected 弃用(与 2026-08-05 历史弃用原因一致)。

    expect_date(可选, YYYYMMDD): 非 None 时做数据日期新鲜度校验(fail-closed, F4),
    要求 fund_etf_spot_em「数据日期」列 == expect_date, 陈旧快照(如 9:26 拉到昨日数据)抛
    RuntimeError 拒用旧价(调用方走就绪重试, 仍陈旧则跳过本轮 + severe 告警, 绝不照算旧价)。
    回测盘中增量档(L1807)与 gap-check 层均显式传 expect_date=执行日 today(2026-09-19 F4
    同类面补齐: 盘中档 9:40 也会拉到昨日快照, 不传会把昨开当今日注入 open_map)。
    全量档/历史档不调本函数, 不受影响。

    B4-1(ii)(2026-10-10 #246 故障 B 治本): 兜底泛化到「全部 missing」(不再只 16 前缀 LOF),
    且逐标的独立 —— 主源成功但个别 target 缺有效开盘价 / 主源空/缺列 / 数据日期陈旧(F4)三种
    情形统一收口到 HTTP 兜底; 单标的双源皆失败仅记 missing(下游 gap_check 标「待人工」), 不
    拖累其余标的; 最终 out 为空(全灭)**也不 raise**(#254: raise 决定权上移到调用方 ratio
    判据, 见下方「#254 返回签名变更」)。正常路径(主源新鲜
    且整批命中)行为零变化: missing 为空 ⇒ 不触发兜底。

    #254 返回签名变更(2026-10-12): 现返回 **(out, zero_volume_codes, meta)**:
      · out = {code: open>0}              已取得真实「可证实当日」开盘价
      · zero_volume_codes = [code, ...]   「可证实当日零成交」(见 _fetch_intraday_open_via_http)
      · meta = {"main_source_ok": bool, "fallback_used": bool}  供豁免 src_ctx 判定
    空轮语义(#254 冻结): target=0(无对象可缺)⇒ 返回 ({}, [], meta), **不 raise**(正常空档)。
    本函数**不再 raise**(fail-closed 决定权上移到 compute_intraday 的 ratio 判据)。
    """
    import warnings
    try:
        import akshare as ak
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"akshare 不可用: {type(e).__name__}: {e}") from e
    target = [str(c) for c in codes]
    if not target:
        return {}, [], {"main_source_ok": False, "fallback_used": False}
    out = {}
    zero_volume_codes = []
    meta = {"main_source_ok": False, "fallback_used": False}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        # 主源: 东财 ETF 实时行情(覆盖 15 前缀场内 ETF; 16 前缀 LOF 不在该源)
        try:
            df = ak.fund_etf_spot_em()
        except Exception as e:  # noqa: BLE001
            # 2026-09-23 东财 push2 家族封禁(HTTP 000, 连续 6h+, 本机+云上双地实测):
            # 主源拉取失败 → 对全部 target 走腾讯(主)+新浪(备)双源兜底(逐标的独立,
            # 见 _fetch_intraday_open_via_http)。#254: 兜底现不再 raise, 返回分类结果;
            # 失败原因打 stderr 便于排查(不再包成 RuntimeError 终止链)。
            # 转义 str 的全部记录分隔符，防异常正文伪造价格/汇总/wrapper END 日志。
            print(f"   [就绪闸] 主源 fund_etf_spot_em 失败({type(e).__name__}: {str(e)!a}), 全量走双源兜底",
                  file=sys.stderr, flush=True)
            sub_out, sub_zv = _fetch_intraday_open_via_http(target, expect_date=expect_date)
            return sub_out, sub_zv, {"main_source_ok": False, "fallback_used": True}

        # 主源"可用"判定(2026-10-10 #246 B4-1(ii)): 非空 + 含必需列。空/缺列不再直接
        # raise, 而是并入下方「全部 missing」兜底(main_cols_ok=False ⇒ out 空 ⇒ 全走兜底)。
        main_cols_ok = (
            df is not None and not getattr(df, "empty", True)
            and "代码" in df.columns and "开盘价" in df.columns
        )
        date_stale = False
        if main_cols_ok and expect_date is not None:
            # F4 数据日期新鲜度校验(2026-09-19): 37 列实测含「数据日期」(pandas Timestamp,
            # 如 2026-09-18)。9:26 若源返回昨日快照(开盘价非空但陈旧), 照算 gap 可能误剔
            # 真实跳空 —— 陈旧等同取不到当日真实开盘价。2026-10-10(#246 B4-1(ii)): 陈旧不再
            # 直接 raise, 改「兜底优先」——整批不用主源陈旧价, 全部走实时 HTTP 兜底(兜底拿
            # 即时行情, 比陈旧快照更新鲜); 兜底亦失败才由下方终检 raise。
            try:
                _verify_spot_data_date(df, expect_date)
            except RuntimeError:
                date_stale = True
        if main_cols_ok and not date_stale:
            meta["main_source_ok"] = True
            for _, row in df[df["代码"].isin(target)].iterrows():
                try:
                    op = float(row.get("开盘价"))
                except (TypeError, ValueError):
                    continue
                if op and op > 0:
                    out[str(row["代码"])] = op

        # 兜底源(新浪/腾讯行情直连, 逐标的独立): 对「全部 missing」启用单标的 HTTP 兜底
        # (2026-10-10 #246 B4-1(ii): 由原「仅 16 前缀 LOF」泛化到全部 missing)。三种情形
        # 统一收口到这里 —— ①主源成功但个别 target 缺有效开盘价 ②主源空/缺列 ③数据日期陈旧
        # (兜底优先, 见上)。单标的失败仅记 missing(不拖累其他), 全灭时兜底函数内部 raise。
        missing = [c for c in target if c not in out]
        if missing:
            # 逐标的独立分类(#254): 零成交码 → zero_volume_codes(可返回类); 其余 → unfetchable
            sub_out, sub_zv = _fetch_intraday_open_via_http(missing, expect_date=expect_date)
            out.update(sub_out)
            zero_volume_codes.extend(sub_zv)
            meta["fallback_used"] = True
    # #254: 不再 raise(fail-closed 决定权上移到 compute_intraday 的 ratio 判据; 空轮已 early-return)
    return out, zero_volume_codes, meta


def _fetch_intraday_open_via_http(codes, expect_date=None):
    """双源直连取场内 ETF/LOF 今开价(腾讯主 + 新浪备, 逐标的独立), 返回 {code: open}。

    2026-09-23 泛化(由 _fetch_lof_open_via_http 仅 16 前缀 LOF 泛化到全部 15/16 前缀):
    fund_etf_spot_em(东财 push2 家族)拉取失败/未覆盖时的兜底。前缀规则:
    code[0]=='5' → sh(上交所), '1' → sz(深交所)。
    腾讯: https://qt.gtimg.cn/q=sh510300 / sz159920, 返回 GBK 波浪号分隔, split('~')[5]=今开价,
          时间戳字段 [30]=YYYYMMDDHHMMSS 用于当日性校验(等效 F4, 2026-09-23 加)。
    新浪: https://hq.sinajs.cn/list=sh510300 / sz159920, 需 header Referer=finance.sina.com.cn,
          返回 GBK 逗号分隔, split(',')[1]=今开价, 日期字段 [30]=YYYY-MM-DD 用作当日性锚。

    2026-10-10(#246 故障 B 治本, B4-1(i)), 两处加固:
      · 腾讯失败(**含时间戳缺失/非当日** = 当日性无法确认)不再直接 raise 终止兜底链, 而是
        降级新浪 —— 新浪自带日期字段[30](YYYY-MM-DD)作当日性锚(等效 F4);
      · **逐标的独立**: 单标的双源皆失败 → 记 missing(继续下一标的, 不 raise), 不拖累其他
        标的。**全部标的均失败**(结果为空)亦**不 raise**(#254): 空集/全灭统一返回
        ({}, []), 由调用方按 ratio 判据决定是否 fail-closed(见末尾「#254 治本」段)。

    expect_date(可选, YYYYMMDD): 非 None 时用命中源的日期字段前 8 位 == expect_date 校验
    当日性(腾讯时间戳[30] / 新浪日期[30]); 无日期字段或非当日 → 该源拒用(fail-closed, 同
    F4 "陈旧快照拒用"精神, 不许拿 0/空值/无法证实当日的价格当今开)。expect_date=None 时不
    校验(回测历史档)。任一目标双源均取不到真实>0 今开价 → 该目标记 missing(不 raise);
    全灭(out/zero_volume_codes 皆空)亦**不 raise**(#254, 见末尾治本段)。
    2026-09-23 云上+本地实测: 两源均 8/8 成功、逐位一致(561120 今开=1.250)。

    #254 治本(2026-10-12,放宽方案 A)返回签名变更: 现返回 **(out, zero_volume_codes)**:
      · out = {code: open>0}                已取得真实「可证实当日」开盘价
      · zero_volume_codes = [code, ...]     **可证实当日零成交**(两源之一 [30]==expect_date 且
        今开 <=0/无值)—— 判为可返回类(不注入 open, 也不再 raise);这是「放宽」的核心:
        主源健康、仅个别标的 09:40 前零成交的日子不再先炸在旧 :917-920 全灭 raise。
      其余(两源皆不可证实当日)既非 priced 又非 zero_volume = 取不到(unfetchable),
      由调用方按 ratio 判据决定是否 fail-closed(raise -> exit5), 本函数**不再 raise**。
    """
    import requests  # 已有依赖(us_stock_morning.py 同用)

    _SINA_HEADERS = {"Referer": "https://finance.sina.com.cn"}
    codes = [str(c) for c in codes]

    def _date_matches(field, expect):
        """日期字段前 8 位 == expect(YYYYMMDD)? 无法解析返回 False。

        腾讯时间戳[30]=YYYYMMDDHHMMSS(14 位)、新浪日期[30]=YYYY-MM-DD(带 '-');先去 '-' 再
        取前 8 位比对(与旧码 `ts[:8] == expect_date` 同口径)。
        """
        if not field:
            return False
        norm = str(field).strip().replace("-", "")
        head = norm[:8]
        return len(norm) >= 8 and head.isdigit() and head == expect

    def _classify(fields, open_idx, date_idx, src):
        """单源单标的分类 → ('priced', p) / ('zero_volume', evidence) / ('unknown', None)。

        判据(设计稿 §六 V2, 冻结): 日期位 == expect_date(今日) 且 今开 <=0/无值 ⇒ 当日零成交。
        无 expect_date(回测历史档)⇒ 不做日期锚: 有 >0 价判 priced(与旧码一致), 否则 unknown
        (无法证实当日 ⇒ 归 unfetchable; zero_volume **必须**有当日日期锚, 无锚不判)。
        字段索引: 腾讯 [5]=今开/[30]=时间戳;新浪 [1]=今开/[30]=日期(量单位差 100 倍, 此处不比量)。
        """
        raw = fields[open_idx] if len(fields) > open_idx else None
        try:
            p = float(raw) if raw is not None else None
        except (TypeError, ValueError):
            p = None
        has_date_anchor = (expect_date is not None
                           and len(fields) > date_idx
                           and _date_matches(fields[date_idx], expect_date))
        if p is not None and p > 0:
            if expect_date is None or has_date_anchor:
                return ("priced", p)
            return ("unknown", None)          # 有价但日期不可证实当日 → 拒用(与旧码一致)
        # p <= 0 或无值: 仅「当日日期锚成立」才判零成交
        if has_date_anchor:
            return ("zero_volume", f"{src}:date={expect_date} raw_open={raw!r}")
        return ("unknown", None)

    out = {}
    zero_volume_codes = []
    for code in codes:
        prefix = "sh" if code.startswith("5") else "sz"
        symbol = f"{prefix}{code}"
        priced = None
        zv_evidence = None

        # --- 腾讯(主): 价 split('~')[5] + 当日性锚 时间戳[30] ---
        try:
            r = requests.get(f"https://qt.gtimg.cn/q={symbol}", timeout=10)
            fields = r.content.decode("gbk", errors="replace").split("~")
            kind, val = _classify(fields, 5, 30, "tencent")
            if kind == "priced":
                priced = val
            elif kind == "zero_volume":
                zv_evidence = val
        except (requests.RequestException, ValueError, IndexError):
            pass
        # 腾讯取不到 / 时间戳缺失或非当日 → 降级新浪(2026-10-10 #246 B4-1(i)): 不 raise

        # --- 新浪(备 + 当日性锚): 价 split(',')[1] + 日期字段[30]=YYYY-MM-DD ---
        if priced is None:
            try:
                r = requests.get(f"https://hq.sinajs.cn/list={symbol}",
                                 headers=_SINA_HEADERS, timeout=10)
                fields = r.content.decode("gbk", errors="replace").split(",")
                kind, val = _classify(fields, 1, 30, "sina")
                if kind == "priced":
                    priced = val
                elif kind == "zero_volume":
                    zv_evidence = zv_evidence or val
            except (requests.RequestException, ValueError, IndexError):
                pass

        if priced is not None:
            out[code] = priced
        elif zv_evidence is not None:
            zero_volume_codes.append(code)
        # else: 两源皆不可证实当日 → 取不到(unfetchable, 两个返回集合都不含)

    return out, zero_volume_codes


def _calendar_days(d1, d2):
    """两个 YYYYMMDD 日期字符串间的自然日天数(max 0)。"""
    try:
        dd1 = datetime.strptime(d1, "%Y%m%d")
        dd2 = datetime.strptime(d2, "%Y%m%d")
        return max((dd2 - dd1).days, 0)
    except (ValueError, TypeError):
        return 0


# 盘中占位哨兵: 2026-09-08 事故 —— 盘中全市场占位行 accum_nav=1.5/open=1.49 同值假数据,
# 盘后 backfill 把 etf_name/close/open 覆盖成真实值但 accum_nav 残留 1.5(混合行)。
# current_price 取值若命中该哨兵, 回退上一真实日, 防虚高收益率(占位 1.5 vs 真实 ~1.5x 可差 80%+)。
# 判定单一来源: app/collector/nav_placeholder_defense.py(单哨兵 accum_nav=1.5 + 前后日不连续)。
def _nav_skip_placeholder(prices, open_map, etf_code, dates, ref_date):
    """取 ref_date(或回退最近可用日)的 accum_nav, 跳过盘中占位残留日。

    判定(单一来源 is_placeholder_row): 该日 accum_nav≈1.5 且与前后交易日不连续
    (孤立跳变到 1.5)= 占位残留, 继续沿 dates 往前找真实日。
    open=1.49 只作辅助线索不作必要条件(9/8 事故 backfill 已把 open 全覆盖成真实值,
    真残留 open 无一等于 1.49)。
    纯占位行(etf_name=etf_code)已被 _batch_load_etf_prices 的 etf_name<>etf_code 过滤,
    这里只拦「过滤后仍残留 1.5 的混合行」。
    返回 (current_nav, price_date) 或 (None, None)(无可用价)。
    """
    if not dates or not ref_date:
        return None, None
    i = bisect.bisect_right(dates, ref_date) - 1  # ref_date 及之前的最近日期
    while i >= 0:
        d = dates[i]
        nav = prices.get(d)
        if nav is None or nav <= 0:
            i -= 1
            continue
        prev_date = dates[i - 1] if i >= 1 else None
        next_date = dates[i + 1] if i + 1 < len(dates) else None
        prev_nav = prices.get(prev_date) if prev_date is not None else None
        next_nav = prices.get(next_date) if next_date is not None else None
        # gap 维度(9/9): dates 是已排序日期列表, 但中间缺交易日时索引差≠交易日差
        # (长缺口场景 530000 相邻行索引差=1 实际间隔 41), 走交易日历算真实间隔。
        prev_gap = trading_gap_between(prev_date, d) if prev_date is not None else None
        next_gap = trading_gap_between(d, next_date) if next_date is not None else None
        if is_placeholder_row(nav, prev_nav, next_nav, prev_gap, next_gap):
            i -= 1  # 占位残留混合行, 继续往前找真实日
            continue
        return nav, d
    return None, None


def _backtest_one(signal_date, prices, sorted_dates_list, etf_code, etf_name, stop_profit,
                  index_id=None, signal=None, track_tier=None, track_score=None,
                  match_method=None, track_low_confidence=None, today=None, hold_days=HOLD_DAYS,
                  market_state=None, rating=None, sell_mode=None, sell_signals=None, market_tier=None, market_tier_all=None, market_tier_cyb=None,
                  open_map=None, close_map=None):
    """单笔信号回测: 信号日买入 1000 元, 持有期内止盈或满 hold_days 卖出。

    prices: 该 ETF 的 {date: accum_nav} 字典(已由调用方从 price_map 取出)。
    today: 全局最新数据日(YYYYMMDD), 用于持仓中trade预估; None 时回退本ETF最后日期。
    hold_days: 最大持有交易日(per-mode, A/B/C/D=10, E=5, F=15; G/H/I=None 信号驱动不用)。
    market_state: 大盘择时状态(True=多头进场允许/False=空头跳过过滤; 非A股类标True)。
    sell_mode: 卖出模式 key(A-K), G/H/I 走信号驱动卖出分支。
    sell_signals: 该指数 [(date, signal)] 按日期排序的卖出信号时间线(G/H/I 用, 可能为 [])。
    返回 dict {signal_date, index_id, signal, buy_date, sell_date, etf_code, etf_name,
              track_tier, track_score, match_method, track_low_confidence,
              buy_price, sell_price, shares, profit, return_pct, hold_days, sell_reason,
              current_price, market_state, rating}
    或 None(信号日无价格/买入失败/持仓中无当前价)。

    持仓中trade: 信号日后不足 hold_days 个交易日时, 不丢弃, 按当前价预估盈亏
    (sell_date="", sell_price=0, current_price=当前价, sell_reason="持有中"),
    预估 profit 正常计入统计(不隔离), 详见 _compute_stats 的 holding_count。
    """
    if not prices:
        return None

    buy_nav = prices.get(signal_date)
    if buy_nav is None or buy_nav <= 0:
        return None  # 信号日无 ETF 价格

    # 买入价口径:
    #  - KELLY_BUY_NEXTDAY=1(v1.1.4 起默认, 真实跟单): 信号日收盘后固化, 实际次日开盘才能成交。
    #    买入价 = 信号日 accum_nav × (次日原始 open / 信号日原始 close), 即把次日开盘价
    #    换算成 accum_nav 等价值(scale-free, 正确处理分红/份额折算, 见 kelly-nextday-open-backtest.md §1.1)。
    #  - KELLY_BUY_NEXTDAY=0(旧基线): 直接取信号日 accum_nav(当日收盘等价)。
    # 伪跳空剔除(报告 §1.4): 若 |次日open/信号日close - 1| > 20%(份额折算等, 非真实可交易跳空),
    # 次日开盘价不可用, 整笔剔除(基线与次日同口径剔除, 保证可比)。
    # 真实可成交买入价(方案C, #90 2026-09-09): 前端「买价」列展示真实市价, 回测收益率仍用复权 buy_price。
    # KELLY_BUY_NEXTDAY=1: 真实买价=次日真实原始开盘价(nxt_open); =0: 信号日真实原始收盘。
    # 盘中档(compute_intraday)注入 open_map[c][next_date]=akshare 真实开盘后, nxt_open 即该真实开盘价, 自动取到。
    if KELLY_BUY_NEXTDAY:
        sig_close = close_map.get(etf_code, {}).get(signal_date) if close_map else None
        nxt_open = open_map.get(etf_code, {}).get(_next_trading_day(signal_date, sorted_dates_list)) if open_map else None
        if sig_close is None or sig_close <= 0 or nxt_open is None or nxt_open <= 0:
            return None  # 缺原始价, 无法按次日开盘重定价
        gap = nxt_open / sig_close - 1.0
        if abs(gap) > PSEUDO_GAP_EXCLUDE:
            return None  # 伪跳空(份额折算), 剔除该笔
        buy_nav = buy_nav * (1.0 + gap)
        real_buy = nxt_open
    else:
        # 旧基线: 直接取信号日 accum_nav(当日收盘等价); 真实买价=信号日真实原始收盘(缺失时回退开盘)
        real_buy = close_map.get(etf_code, {}).get(signal_date) if close_map else None
        if not real_buy or real_buy <= 0:
            real_buy = open_map.get(etf_code, {}).get(signal_date) if open_map else None

    # 真实买入日期(方案C, #90 同族 #72 2026-09-09): 与 real_buy_price 配套, 前端「计划买入时间」列下行
    # 展示真实成交日, 不再用 trades 并集近似(并集缺真实交易日会错位)。KELLY_BUY_NEXTDAY=1: 次日开盘成交,
    # 真实买入日=signal_date 下一交易日(与 nxt_open 同源 _next_trading_day); =0: 当日收盘=signal_date 当天。
    # 仅新增展示字段, 不动 buy_date(signal_date 语义) → 峰值持仓/年化/周期过滤统计口径零变化。
    _ntd = _next_trading_day(signal_date, sorted_dates_list) if KELLY_BUY_NEXTDAY else signal_date
    real_buy_date = _ntd if _ntd else signal_date

    # 买入(含费率)
    buy_price, shares, _comm, _tf = _buy_with_fees(BUY_AMOUNT, buy_nav, etf_code, _KELLY_FEE_CONFIG)
    if shares <= 0:
        return None

    # 用 bisect 找未来 hold_days 个交易日
    dates = sorted_dates_list
    idx = bisect.bisect_right(dates, signal_date)

    # 模式 G/H/I: 信号驱动卖出(每笔交易查对应指数后续 sell/sell_stop_loss 信号, 无则持有至回测结束)。
    # 置于 future_dates 之前: G/H/I 的 hold_days=None, 不参与固定持有日切片。
    if sell_mode in ("G", "H", "I"):
        return _backtest_signal_sell(
            signal_date, prices, dates, etf_code, sell_mode, signal, sell_signals, today,
            index_id, etf_name, track_tier, track_score, match_method, track_low_confidence,
            market_state, rating, buy_price, shares, market_tier, market_tier_all,
            market_tier_cyb,
            open_map=open_map, real_buy=real_buy, close_map=close_map, real_buy_date=real_buy_date,
        )

    future_dates = dates[idx:idx + hold_days]

    # 持仓中: 未来不足 hold_days 个交易日, 按当前价预估盈亏(不丢弃, 含未实现综合表现)
    if len(future_dates) < hold_days:
        ref_today = today if today else (dates[-1] if dates else None)
        # 占位残留防御(2026-09-08 事故): ref_today 若是 accum_nav=1.5/open=1.49 混合行,
        # 回退上一真实日, 防 current_price 取 1.5 虚高收益率。
        current_nav, price_date = _nav_skip_placeholder(prices, open_map, etf_code, dates, ref_today)
        if current_nav is None or current_nav <= 0:
            return None  # 无当前价, 无法预估
        # 真实当前价(方案C, #90): price_date 对应真实原始价(open 优先, close 兜底);
        # 盘中档注入 T+1 真实开盘 op 后, price_date=next_date 时取到的即 op。
        real_cur = None
        if price_date:
            _om = (open_map or {}).get(etf_code, {})
            real_cur = _om.get(price_date)
            if not real_cur and close_map:
                real_cur = close_map.get(etf_code, {}).get(price_date)
        _sp, _sell_amount, _comm2, _tf2, net, _st = _sell_with_fees(shares, current_nav, etf_code, _KELLY_FEE_CONFIG)
        profit = net - BUY_AMOUNT
        return_pct = profit / BUY_AMOUNT * 100
        # hold_days 用交易日口径(与已卖出 L264 一致): price_date 在 future_dates 的序号+1.
        # 修复: 原用 _calendar_days(signal_date, ref_today) 按全局 today 算自然日, 但
        # current_price 可能回退到本 ETF 滞后日期(如 7/28), 两者不匹配致 hold_days 虚高
        # (如显示 18 天, 实际仅 6 个交易日). 改跟踪 price_date + 交易日口径, 不超 hold_days.
        try:
            hold = future_dates.index(price_date) + 1
        except ValueError:
            hold = 0  # price_date == signal_date(当天买入, 无后续交易日)
        return {
            "signal_date": signal_date,
            "index_id": index_id,
            "signal": signal,
            "buy_date": signal_date,
            "sell_date": "",
            "etf_code": etf_code,
            "etf_name": etf_name,
            "track_tier": track_tier,
            "track_score": track_score,
            "match_method": match_method,
            "track_low_confidence": track_low_confidence,
            "buy_price": round(buy_price, 6),
            "sell_price": 0,
            "shares": round(shares, 6),
            "profit": round(profit, 4),
            "return_pct": round(return_pct, 4),
            "hold_days": hold,
            "sell_reason": "持有中",
            "current_price": round(current_nav, 6),
            "real_buy_price": round(real_buy, 6) if real_buy else 0,
            "real_buy_date": real_buy_date,
            "real_current_price": round(real_cur, 6) if real_cur else 0,
            "market_state": market_state,
            "market_tier": market_tier,
            "market_tier_all": market_tier_all,
            "market_tier_cyb": market_tier_cyb,
            "rating": rating,
        }

    # 模式 A/E/F: 最后一天卖出(不止盈); 模式 B/C/D: 逐日检查止盈
    sell_date = future_dates[-1]  # 默认最后一天(D+hold_days)
    sell_reason = "到期"
    if stop_profit is not None:
        for d in future_dates:
            nav = prices[d]
            unrealized = nav / buy_price - 1  # 未实现收益率(小数)
            if unrealized >= stop_profit:
                sell_date = d
                sell_reason = "止盈"
                break

    sell_nav = prices[sell_date]
    sell_price, _sell_amount, _comm2, _tf2, net, _st = _sell_with_fees(shares, sell_nav, etf_code, _KELLY_FEE_CONFIG)

    profit = net - BUY_AMOUNT
    return_pct = profit / BUY_AMOUNT * 100
    hold = future_dates.index(sell_date) + 1  # D+1=1, ..., D+10=10

    return {
        "signal_date": signal_date,
        "index_id": index_id,
        "signal": signal,
        "buy_date": signal_date,
        "sell_date": sell_date,
        "etf_code": etf_code,
        "etf_name": etf_name,
        "track_tier": track_tier,
        "track_score": track_score,
        "match_method": match_method,
        "track_low_confidence": track_low_confidence,
        "buy_price": round(buy_price, 6),
        "sell_price": round(sell_price, 6),
        "shares": round(shares, 6),
        "profit": round(profit, 4),
        "return_pct": round(return_pct, 4),
        "hold_days": hold,
        "sell_reason": sell_reason,
        "current_price": 0,
        "real_buy_price": round(real_buy, 6) if real_buy else 0,
        "real_buy_date": real_buy_date,
        "real_current_price": 0,
        "market_state": market_state,
        "market_tier": market_tier,
        "market_tier_all": market_tier_all,
        "market_tier_cyb": market_tier_cyb,
        "rating": rating,
    }


def _backtest_signal_sell(signal_date, prices, dates, etf_code, sell_mode, signal, sell_signals,
                          today, index_id, etf_name, track_tier, track_score, match_method,
                          track_low_confidence, market_state, rating, buy_price, shares, market_tier=None, market_tier_all=None, market_tier_cyb=None,
                          open_map=None, real_buy=None, close_map=None, real_buy_date=None):
    """模式 G/H/I 信号驱动卖出(每笔交易独立, 混合指数回测)。

    G: 对应指数后续第一个 sell 信号日卖出, 无 sell 信号则持有至回测结束。
    H: sell OR sell_stop_loss 任一信号(取最早日)触发卖出。
    I: buy_special(追关注)交易用 H 逻辑, 其他交易用 G 逻辑。
    卖出价 = 信号日当日 ETF 收盘价(accum_nav)。sell_signals 为该指数 [(date, signal)] 按日期排序。
    返回与 _backtest_one 同结构 dict, 或 None(无当前价无法预估)。
    """
    # 真实买入日期兜底(方案C, #72): 调用方(_backtest_one)已传真实值; 防其他调用点漏传时自算。
    if not real_buy_date:
        _ntd_s = _next_trading_day(signal_date, dates) if KELLY_BUY_NEXTDAY else signal_date
        real_buy_date = _ntd_s if _ntd_s else signal_date
    # 决定该笔交易的卖出信号类型集合: 读 SELL_MODES 配置(G=sell / H=sell+sell_stop_loss /
    # I=buy_special 追关注用 special_sell_types, 其他用 sell_types), 不硬编码模式逻辑
    mode_def = SELL_MODES[sell_mode]
    special_types = mode_def.get("special_sell_types")
    if signal == "buy_special" and special_types:
        sell_types = special_types
    else:
        sell_types = mode_def.get("sell_types") or ("sell",)

    # 找买入日之后第一个匹配卖出信号日(要求该 ETF 当日有价格可卖出)
    sell_date = None
    sell_reason = None
    for d, sig in (sell_signals or []):
        if d <= signal_date or sig not in sell_types:
            continue
        if prices.get(d):
            sell_date = d
            sell_reason = "追止损卖出" if sig == "sell_stop_loss" else "卖出信号"
            break

    if sell_date is None:
        # 无匹配卖出信号: 持有至回测结束, 按当前价预估盈亏(复用持仓中口径)
        ref_today = today if today else (dates[-1] if dates else None)
        # 占位残留防御(2026-09-08 事故): ref_today 若是 accum_nav=1.5/open=1.49 混合行,
        # 回退上一真实日, 防 current_price 取 1.5 虚高收益率。
        current_nav, price_date = _nav_skip_placeholder(prices, open_map, etf_code, dates, ref_today)
        if current_nav is None or current_nav <= 0:
            return None
        # 真实当前价(方案C, #90): price_date 对应真实原始价(open 优先, close 兜底)
        real_cur = None
        if price_date:
            _om = (open_map or {}).get(etf_code, {})
            real_cur = _om.get(price_date)
            if not real_cur and close_map:
                real_cur = close_map.get(etf_code, {}).get(price_date)
        _sp, _sell_amount, _comm2, _tf2, net, _st = _sell_with_fees(shares, current_nav, etf_code, _KELLY_FEE_CONFIG)
        profit = net - BUY_AMOUNT
        return_pct = profit / BUY_AMOUNT * 100
        try:
            hold = dates.index(price_date) - dates.index(signal_date)
        except ValueError:
            hold = 0  # price_date == signal_date(无后续交易日)
        return {
            "signal_date": signal_date,
            "index_id": index_id,
            "signal": signal,
            "buy_date": signal_date,
            "sell_date": "",
            "etf_code": etf_code,
            "etf_name": etf_name,
            "track_tier": track_tier,
            "track_score": track_score,
            "match_method": match_method,
            "track_low_confidence": track_low_confidence,
            "buy_price": round(buy_price, 6),
            "sell_price": 0,
            "shares": round(shares, 6),
            "profit": round(profit, 4),
            "return_pct": round(return_pct, 4),
            "hold_days": hold,
            "sell_reason": "持有中",
            "current_price": round(current_nav, 6),
            "real_buy_price": round(real_buy, 6) if real_buy else 0,
            "real_buy_date": real_buy_date,
            "real_current_price": round(real_cur, 6) if real_cur else 0,
            "market_state": market_state,
            "market_tier": market_tier,
            "market_tier_all": market_tier_all,
            "market_tier_cyb": market_tier_cyb,
            "rating": rating,
        }

    # 有匹配卖出信号日: 当日收盘卖出
    sell_nav = prices[sell_date]
    sell_price, _sell_amount, _comm2, _tf2, net, _st = _sell_with_fees(shares, sell_nav, etf_code, _KELLY_FEE_CONFIG)
    profit = net - BUY_AMOUNT
    return_pct = profit / BUY_AMOUNT * 100
    try:
        hold = dates.index(sell_date) - dates.index(signal_date)
    except ValueError:
        hold = 1
    return {
        "signal_date": signal_date,
        "index_id": index_id,
        "signal": signal,
        "buy_date": signal_date,
        "sell_date": sell_date,
        "etf_code": etf_code,
        "etf_name": etf_name,
        "track_tier": track_tier,
        "track_score": track_score,
        "match_method": match_method,
        "track_low_confidence": track_low_confidence,
        "buy_price": round(buy_price, 6),
        "sell_price": round(sell_price, 6),
        "shares": round(shares, 6),
        "profit": round(profit, 4),
        "return_pct": round(return_pct, 4),
        "hold_days": hold,
        "sell_reason": sell_reason,
        "current_price": 0,
        "real_buy_price": round(real_buy, 6) if real_buy else 0,
        "real_buy_date": real_buy_date,
        "real_current_price": 0,
        "market_state": market_state,
        "market_tier": market_tier,
        "market_tier_all": market_tier_all,
        "market_tier_cyb": market_tier_cyb,
        "rating": rating,
    }


def _compute_kelly(win_rate, pl_ratio):
    """凯利公式 f* = p - q/b, half_kelly = f*/2 * 100, tier 保守/均衡/激进。

    复用 public_fund.py 同口径: clamp f* [0,1], half_kelly [0,90]。
    """
    p = win_rate
    q = 1 - p
    b = pl_ratio if pl_ratio and pl_ratio > 0 else 0

    if b > 0:
        f_star = p - q / b
    else:
        f_star = 0.0
    f_star = max(0.0, min(1.0, f_star))

    half_kelly = f_star / 2 * 100
    half_kelly = max(0.0, min(90.0, half_kelly))

    if half_kelly < 30:
        tier = "保守"
    elif half_kelly < 60:
        tier = "均衡"
    else:
        tier = "激进"

    return round(f_star, 4), round(half_kelly, 2), tier


def _max_concurrent(trades):
    """最大同时持仓笔数: 按 buy_date/sell_date 区间重叠算(扫描线, 同日先买后卖=保守)。

    持仓中trade(sell_date 空)视为至今仍持有, 用远期哨兵日期 "99999999"。
    """
    if not trades:
        return 0
    _SENTINEL = "99999999"
    events = []
    for t in trades:
        events.append((t["buy_date"], 0))   # 0=buy, 先处理(保守, 同日买入算占用)
        events.append((t.get("sell_date") or _SENTINEL, 1))  # 1=sell, 后处理; 持仓中->远期
    events.sort()
    cur = max_conc = 0
    for _date, etype in events:
        if etype == 0:
            cur += 1
            if cur > max_conc:
                max_conc = cur
        else:
            cur -= 1
    return max_conc


def _years_from_trades(trades):
    """从交易 buy_date 跨度算年数(用于 all 周期年化)。"""
    if not trades:
        return 1.0
    dates = [t["buy_date"] for t in trades]
    d_min = datetime.strptime(min(dates), "%Y%m%d")
    d_max = datetime.strptime(max(dates), "%Y%m%d")
    days = (d_max - d_min).days
    return max(days / 365.25, 1.0 / 365.25)  # 至少1天


def _max_drawdown(trades, buy_amount=None):
    """最大累计收益回撤(按 sell_date 时序): 返回 (abs元, pct%)。

    pct = 回撤绝对值 / 总投入 × 100。
    """
    if buy_amount is None:
        buy_amount = BUY_AMOUNT
    if not trades:
        return 0.0, 0.0
    # 持仓中trade(sell_date 空)排到时序末尾(预估盈亏在"现在"实现)
    sorted_t = sorted(trades, key=lambda t: t.get("sell_date") or "99999999")
    cumulative = 0.0
    peak = 0.0
    max_dd_abs = 0.0
    for t in sorted_t:
        cumulative += t["profit"]
        if cumulative > peak:
            peak = cumulative
        dd = peak - cumulative
        if dd > max_dd_abs:
            max_dd_abs = dd
    total_invest = len(trades) * buy_amount
    pct = (max_dd_abs / total_invest * 100) if total_invest > 0 else 0.0
    return round(max_dd_abs, 4), round(pct, 4)


def _annualized_return(return_pct_max_holding, period_key, trades):
    """年化收益率(%)。基于峰值资金收益率开方(D修正)。

    return_pct_max_holding = total_profit/峰值占用资金*100 (峰值资金收益率, 非平均化)。
    y1=return_pct_max_holding; y3=(1+r)^(1/3)-1; y5=(1+r)^(1/5)-1;
    y10=(1+r)^(1/10)-1; all=(1+r)^(1/years)-1。
    r=return_pct_max_holding/100。负收益 r<=-1 时返回0(无法开方)。
    """
    r = return_pct_max_holding / 100.0
    if r <= -1:
        return 0.0
    if period_key == "y1":
        return round(return_pct_max_holding, 4)
    elif period_key == "y3":
        return round(((1 + r) ** (1.0 / 3) - 1) * 100, 4)
    elif period_key == "y5":
        return round(((1 + r) ** (1.0 / 5) - 1) * 100, 4)
    elif period_key == "y10":
        return round(((1 + r) ** (1.0 / 10) - 1) * 100, 4)
    else:  # all
        years = _years_from_trades(trades)
        if years <= 0:
            return round(return_pct_max_holding, 4)
        return round(((1 + r) ** (1.0 / years) - 1) * 100, 4)


def _guidance(quad_key, mode_key):
    """跟单操作指引: 看到X信号 -> 信号日收盘买10000元Y类型ETF -> 按模式卖出。"""
    quad_label = QUADRANT_META[quad_key]["label"]
    mode_def = SELL_MODES[mode_key]
    if mode_def.get("signal"):
        # G/H/I: 信号驱动卖出, 完整文案从 SELL_MODES guidance_desc 读(与 desc 同源一处维护, 新加模式不漏)
        sell_str = mode_def.get("guidance_desc") or mode_def.get("desc") or "信号触发卖出"
        return f"看到{quad_label} → 信号日收盘买{BUY_AMOUNT}元匹配ETF → {sell_str}"
    hd = mode_def["hold_days"]
    if mode_def["stop_profit"] is None:
        sell_str = f"持有{hd}天到期卖出"
    else:
        pct = int(mode_def["stop_profit"] * 100)
        sell_str = f"持有至{pct}%止盈或{hd}天到期卖出"
    return f"看到{quad_label} → 信号日收盘买{BUY_AMOUNT}元匹配ETF → {sell_str}"


def _compute_stats(trades, period_key="all", buy_amount=None):
    """聚合统计: 胜率/盈亏比/mean_return/凯利/连胜连败等。"""
    if buy_amount is None:
        buy_amount = BUY_AMOUNT
    n = len(trades)
    if n == 0:
        return {
            "n": 0, "win_count": 0, "lose_count": 0,
            "win_rate": 0, "pl_ratio": None, "mean_return": 0,
            "total_return": 0, "avg_hold_days": 0,
            "kelly_f": 0, "half_kelly": 0, "kelly_tier": "保守",
            "max_single_win": 0, "max_single_loss": 0,
            "win_streak_max": 0, "lose_streak_max": 0,
            "total_invest": 0, "total_profit": 0, "total_return_pct": 0,
            "max_concurrent": 0, "max_concurrent_capital": 0,
            "return_pct_max_holding": 0,
            "annualized_return": 0, "sharpe": 0,
            "max_drawdown": 0, "max_drawdown_pct": 0, "calmar": 0,
            "holding_count": 0, "holding_capital": 0,
        }

    wins = [t for t in trades if t["profit"] > 0]
    losses = [t for t in trades if t["profit"] <= 0]
    win_count = len(wins)
    lose_count = len(losses)
    win_rate = win_count / n

    avg_win = sum(t["return_pct"] for t in wins) / win_count if win_count else 0.0
    avg_loss_abs = abs(sum(t["return_pct"] for t in losses) / lose_count) if lose_count else 0.0

    # 盈亏比(同 public_fund.py 边界处理)
    if lose_count > 0 and avg_loss_abs > 0:
        pl_ratio = avg_win / avg_loss_abs
    elif win_count > 0 and lose_count == 0:
        pl_ratio = 999.0  # 全胜无亏损
    else:
        pl_ratio = None  # 无胜或全零

    mean_return = sum(t["return_pct"] for t in trades) / n
    total_return = sum(t["profit"] for t in trades) / buy_amount * 100
    avg_hold = sum(t["hold_days"] for t in trades) / n

    kelly_f, half_kelly, kelly_tier = _compute_kelly(win_rate, pl_ratio)

    # 最大单笔盈亏
    max_win = max((t["return_pct"] for t in trades), default=0)
    max_loss = min((t["return_pct"] for t in trades), default=0)

    # 连胜连败(按买入日排序)
    sorted_trades = sorted(trades, key=lambda t: t["buy_date"])
    win_streak = lose_streak = 0
    max_win_streak = max_lose_streak = 0
    for t in sorted_trades:
        if t["profit"] > 0:
            win_streak += 1
            lose_streak = 0
            max_win_streak = max(max_win_streak, win_streak)
        else:
            lose_streak += 1
            win_streak = 0
            max_lose_streak = max(max_lose_streak, lose_streak)

    # 金额 + 总收益(口径修正)
    total_invest = n * buy_amount
    total_profit = round(sum(t["profit"] for t in trades), 4)
    total_return_pct = round(total_profit / total_invest * 100, 4) if total_invest > 0 else 0
    # 最大同时持仓资金占用
    max_conc = _max_concurrent(trades)
    max_concurrent_capital = max_conc * buy_amount
    # 最大持仓收益率 = 最终盈亏 / 峰值占用资金
    return_pct_max_holding = round(total_profit / max_concurrent_capital * 100, 4) if max_concurrent_capital > 0 else 0
    # 年化收益(D修正: 基于峰值资金收益率 return_pct_max_holding 开方, 非平均化 total_return_pct)
    annualized = _annualized_return(return_pct_max_holding, period_key, trades)
    # 夏普比率(无风险利率0, per-trade)
    returns = [t["return_pct"] for t in trades]
    if n > 1:
        _mean = sum(returns) / n
        _var = sum((x - _mean) ** 2 for x in returns) / (n - 1)
        _std = _var ** 0.5
        sharpe = round(_mean / _std, 4) if _std > 0 else 0
    else:
        sharpe = 0
    # 最大回撤
    max_dd_abs, max_dd_pct = _max_drawdown(trades, buy_amount)
    # 卡尔玛比率
    calmar = round(annualized / max_dd_pct, 4) if max_dd_pct > 0 else 0
    # 持仓中trade计数(预估盈亏已计入上面 total_profit/胜率/凯利等, 不隔离; 此处仅计数+标注)
    holding_count = sum(1 for t in trades if not t.get("sell_date"))
    holding_capital = holding_count * buy_amount

    return {
        "n": n,
        "win_count": win_count,
        "lose_count": lose_count,
        "win_rate": round(win_rate, 4),
        "pl_ratio": round(pl_ratio, 2) if pl_ratio is not None else None,
        "mean_return": round(mean_return, 4),
        "total_return": round(total_return, 4),
        "avg_hold_days": round(avg_hold, 2),
        "kelly_f": kelly_f,
        "half_kelly": half_kelly,
        "kelly_tier": kelly_tier,
        "max_single_win": round(max_win, 4),
        "max_single_loss": round(max_loss, 4),
        "win_streak_max": max_win_streak,
        "lose_streak_max": max_lose_streak,
        "total_invest": total_invest,
        "total_profit": total_profit,
        "total_return_pct": total_return_pct,
        "max_concurrent": max_conc,
        "max_concurrent_capital": max_concurrent_capital,
        "return_pct_max_holding": return_pct_max_holding,
        "annualized_return": annualized,
        "sharpe": sharpe,
        "max_drawdown": max_dd_abs,
        "max_drawdown_pct": max_dd_pct,
        "calmar": calmar,
        "holding_count": holding_count,
        "holding_capital": holding_capital,
    }


# ── 主流程 ────────────────────────────────────────────────────────────────────

def _classify_buy_rows(buy_rows, best_etf, etf_freeze, signal_stats, market_map,
                       price_map, open_map, close_map, sorted_dates_map, sell_timeline,
                       market_state, market_dates, market_tiers, cyb_tiers, today_str,
                       latest_signal_date=None, ma3_tag_fn=None):
    """逐信号分类 + 10 模式回测(compute 全量与 compute_intraday 盘中增量共用, 单一实现防漂移 §5.4⑦)。

    buy_rows: [(date, index_id, signal)]; 价格/信号时间线/大盘态已由调用方按口径准备好
    (compute: 全量; compute_intraday: 截断到 T 日 + 注入 T+1 真实开盘价 + 卖出信号截断到 <=T)。
    latest_signal_date: 冻结分时点防御闸(2026-09-18 根治)——只允许 date == latest_signal_date
    (当天盘后新信号)就地补冻, date < latest_signal_date 的历史信号缺失冻结值→拒绝补冻记异常。
    全量档传 etf_daily 最新数据日(与 today_str 同语义, 但需在 needed_etfs 前可算);
    盘中档传 signal_date_str(T 日, 因为盘中 today_str 是 T+1 注入后不可用)。
    ma3_tag_fn: 可选 (sig_date, iid, etf_code, match_method) -> "hit"/"miss"/"na" 打标函数
    (compute/盘中档都传 _ma3_trade_tag; 缺省 None 时不写该列, 供单测按旧形态调用)。
    返回 (quadrants {qk: {mk: [trade,...]}}, 统计 dict)。副作用: 就地写 etf_freeze
    (新信号事件固化 ETF 选择)——是否持久化由调用方决定(全量档保存, 盘中档只读不保存)。
    """
    quadrants = {qk: {mk: [] for mk in SELL_MODES} for qk in QUADRANT_META}
    skipped_no_etf = skipped_no_score = skipped_no_price = 0
    classified = 0
    frozen_used = 0  # 使用已固化 ETF 的信号事件数(历史成交固化, 不随当前 best 变更)

    # ETF track_tier -> 象限后缀映射(none+null -> has_track, 2026-08-24 与首页筛选档4口径统一;
    # tier 仅五态(strong/related/approx/none/None)无脏值, None 键=track_score<30 或 N<30 无分)
    etf_quad_map = {"strong": "strong", "related": "related", "approx": "approx", "none": "has_track",
                    None: "has_track"}

    for date, iid, sig in buy_rows:
        if KELLY_ASOF and date > KELLY_ASOF:
            continue  # 仅验证用: 数据截止复现报告数字
        be, be_frozen = _resolve_etf(date, iid, sig, best_etf, etf_freeze, latest_signal_date)
        if not be:
            skipped_no_etf += 1
            continue
        if be_frozen:
            frozen_used += 1

        etf_code = be["code"]
        tier = be["track_tier"]

        # 信号评级(按 signal_stats 10d score)
        stats_entry = signal_stats.get(iid, {}).get(sig, {})
        score_10d = stats_entry.get("10d", {}).get("score") if isinstance(stats_entry, dict) else None
        if score_10d is None:
            skipped_no_score += 1
            continue  # 无评级, 跳过(不纳入任何象限)

        if score_10d >= RATING_HIGH:
            rating = "high"
        elif score_10d >= RATING_MID:
            rating = "mid"
        else:
            rating = "low"

        # ETF 归类(strong/related/approx/has_track; none+null 同归 has_track, 2026-08-24 口径统一)
        etf_quad = etf_quad_map.get(tier)

        # 大盘择时 market_state: A股类(a/concept/industry)按hs300 MA60实际状态, 非A股类标True不过滤
        market = market_map.get(iid)
        if market in A_STOCK_MARKETS:
            ms = _is_market_bull(date, market_state, market_dates)
        else:
            ms = True
        # 四档 market_tier(v1.1.2 三键): hs300 四档判定。
        mt_all = _market_tier_at(date, market_tiers, market_dates)
        mt = mt_all if market in A_STOCK_MARKETS else ""
        mt_cyb = _market_tier_at(date, cyb_tiers, market_dates)
        mt_cyb = mt_cyb if market in A_STOCK_MARKETS else ""

        # MA3 打标(每基笔一次, 10 个 mode 共享同一 tag; 取值/口径见 TRADE_FIELDS 第 28 列注释)
        ma3_val = ma3_tag_fn(date, iid, etf_code, be.get("match_method")) if ma3_tag_fn else ""

        # 10 模式回测(A-F/J 固定规则 + G/H/I 信号驱动)
        prices = price_map.get(etf_code, {})
        sdates = sorted_dates_map.get(etf_code, [])
        sell_signals = sell_timeline.get(iid, [])  # 该指数卖出信号时间线(G/H/I 用)
        any_valid = False
        for mode_key, mode_def in SELL_MODES.items():
            result = _backtest_one(date, prices, sdates, etf_code, be["name"], mode_def["stop_profit"],
                                   iid, sig, be.get("track_tier"), be.get("track_score"),
                                   be.get("match_method"), be.get("track_low_confidence"),
                                   today=today_str, hold_days=mode_def["hold_days"], market_state=ms, rating=rating,
                                   sell_mode=mode_key, sell_signals=sell_signals, market_tier=mt, market_tier_all=mt_all,
                                   market_tier_cyb=mt_cyb, open_map=open_map, close_map=close_map)
            if result is None:
                continue  # 数据不足(信号日无价格/未来不足 hold_days 天)
            result["ma3"] = ma3_val
            any_valid = True
            # 归入评级象限
            quadrants[f"rating_{rating}"][mode_key].append(result)
            # 归入 ETF 归类象限(如有)
            if etf_quad:
                quadrants[f"etf_{etf_quad}"][mode_key].append(result)
            # 归入信号类型象限(按 signal 字段, 互斥覆盖全体)
            sig_quad = SIG_QUAD_MAP.get(sig)
            if sig_quad:
                quadrants[sig_quad][mode_key].append(result)
            # 归入指数大类象限(按 indicators.yaml market 字段, market 已在循环外算)
            mkt_quad = MARKET_QUAD_MAP.get(market)
            if mkt_quad:
                quadrants[mkt_quad][mode_key].append(result)

        if any_valid:
            classified += 1
        else:
            skipped_no_price += 1

    return quadrants, {
        "classified": classified, "skipped_no_etf": skipped_no_etf,
        "skipped_no_score": skipped_no_score, "skipped_no_price": skipped_no_price,
        "frozen_used": frozen_used,
    }


def _build_outputs(quadrants):
    """由 quadrants 聚合周期统计 + trades 列式文件结构(compute 全量与 compute_intraday 共用)。

    返回 (output, trades_output)。两档结构完全一致, 保证前端同一渲染逻辑可读盘中档。
    """
    output = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "config": {
            "buy_amount": BUY_AMOUNT,
            "hold_days": HOLD_DAYS,
            "sell_modes": SELL_MODES,
            "periods": {k: v["label"] for k, v in PERIODS.items()},
            "period_cutoffs": {k: v["cutoff"] for k, v in PERIODS.items()},
            "rating_thresholds": {"high": RATING_HIGH, "mid": RATING_MID},
            "etf_tiers": ["strong", "related", "approx", "none"],
            "commission_rate": COMMISSION_RATE,
            "slippage": SLIPPAGE,
            "min_commission": MIN_COMMISSION,
            "transfer_fee_rate_sh": TRANSFER_FEE_RATE_SH,
            "buy_signals": list(BUY_SIGNALS),
            "signal_type_quads": SIG_QUAD_MAP,
            "market_quads": MARKET_QUAD_MAP,
            "buy_price_basis": "next_day_open" if KELLY_BUY_NEXTDAY else "signal_day_close",
        },
        "quadrants": {},
    }

    # trades 列文件(列式存储, 每 quadrant x mode 存 all 周期全量, 前端按 cutoff 过滤 y1/y3);
    # 列序 = 模块级常量 TRADE_FIELDS(单一事实源, 与 overfit_monitor.py 共用, 防列序漂移)
    trades_output = {
        # #222(2026-10-11 用户拍板 §23.7): 撤出「每轮必变」元数据 generated_at/period_cutoffs,
        # 令内容本体不变时整文件 md5 稳定 ⇒ data-large 上传判定(md5 变才传)自然跳过、
        # verify-r2(HEAD ETag vs 本地整文件 md5)0 补传。与 #219 parts 同路线治本(病灶=生成器元数据
        # 污染变更判据)。剩余字段只含数据本体(fields/quadrants)+ 常量 buy_amount(不随轮次变, 保留)。
        # 新鲜度可观测性由文件 mtime 承担(告警 B2 判据即 mtime 单源);
        # 展示/追溯用的生成时刻由同批产出的 signal_kelly_backtest.json(见上方 output)generated_at 承担。
        "buy_amount": BUY_AMOUNT,
        "fields": TRADE_FIELDS,
        "quadrants": {},
    }

    for quad_key, quad_meta in QUADRANT_META.items():
        quad_data = {"label": quad_meta["label"], "desc": quad_meta["desc"], "periods": {}, "guidance": {}}
        for mode_key in SELL_MODES:
            quad_data["guidance"][mode_key] = _guidance(quad_key, mode_key)
        for period_key, period_def in PERIODS.items():
            cutoff = period_def["cutoff"]
            period_data = {}
            for mode_key in SELL_MODES:
                all_trades = quadrants[quad_key][mode_key]
                # 按周期过滤(信号买入日期 >= cutoff)
                if cutoff and cutoff != "0":
                    period_trades = [t for t in all_trades if t["buy_date"] >= cutoff]
                else:
                    period_trades = list(all_trades)
                period_data[mode_key] = _compute_stats(period_trades, period_key)
            quad_data["periods"][period_key] = period_data
        output["quadrants"][quad_key] = quad_data
        # trades 文件: 每 quadrant x mode 存 all 周期全量(列式)
        trades_output["quadrants"][quad_key] = {}
        for mode_key in SELL_MODES:
            trades_output["quadrants"][quad_key][mode_key] = [
                [t.get(f, "") for f in TRADE_FIELDS]
                for t in quadrants[quad_key][mode_key]
            ]

    validate_backtest_outputs(output, trades_output, quadrants)

    # 6. 汇总打印
    print("\n=== 回测结果汇总 ===")
    for quad_key in QUADRANT_META:
        for period_key in PERIODS:
            n_a = output["quadrants"][quad_key]["periods"][period_key]["A"]["n"]
            n_b = output["quadrants"][quad_key]["periods"][period_key]["B"]["n"]
            if n_a > 0:
                hk = output["quadrants"][quad_key]["periods"][period_key]["A"]["half_kelly"]
                wr = output["quadrants"][quad_key]["periods"][period_key]["A"]["win_rate"]
                print(f"  {quad_key:14s} {period_key:3s}  A: n={n_a:5d} win_rate={wr:.3f} half_kelly={hk:.1f}%  B: n={n_b:5d}")

    return output, trades_output


def _build_unique_tables(quadrants):
    """基笔唯一化三表(L42 数据瘦身步1, 2026-09-20; 纯新增不消费)。

    由 _classify_buy_rows 的 quadrants 中间态直接生成, 不触碰 _build_outputs 任何逻辑
    (output/trades_output 一行不改, 现有产物零变化)。拆出逻辑三表:
      base     : 每基笔一行 = 20 共享字段(跨 qk/mode 全同, 实证) + 4 个 qk_group 枚举码归属
      variants : 每 mode 一个数组 = 每基笔×mode 的 8 卖出侧字段(随 mode 变); 索引 i ↔ base[i]
      qk_groups: 4 组 qk 枚举(rating/etf/sig/mkt), 每基笔每组恰取 1 个 qk(实证 7608/7608 零例外)

    基笔键 = signal_date|index_id|signal|buy_date|etf_code(前端 _simBaseKey 口径)。
    无损还原: 遍历 base 每行, 20 共享 + 归属 4 码, 对每 mode 取 variants[mode][i] 8 卖出字段,
    按 TRADE_FIELDS 原列序拼回 28 列, 该基笔进归属 qk 的该 mode。逐位对账与体积实测见
    docs/kelly/analysis/kelly-unique-schema-20260920.md。
    注意: 本函数只在 main() 主流程(全量 compute)由环境变量 KELLY_UNIQUE_EXPORT 显式触发,
    compute_intraday 共用 _build_outputs 不触发(盘中档无 40 倍膨胀, 唯一化无必要)。
    """
    # 字段划分(实证见 schema 文档 §一): 共享 20 / 卖出 8(ma3 为 2026-11-24 新增基笔级常量)
    share_fields = ["signal_date", "index_id", "signal", "buy_date", "etf_code", "etf_name",
                    "track_tier", "track_score", "match_method", "track_low_confidence",
                    "buy_price", "shares", "real_buy_price", "real_buy_date",
                    "market_state", "market_tier", "market_tier_all", "market_tier_cyb", "rating",
                    "ma3"]
    sell_fields = ["sell_date", "sell_price", "profit", "return_pct", "hold_days", "sell_reason",
                   "current_price", "real_current_price"]
    key_fields = ["signal_date", "index_id", "signal", "buy_date", "etf_code"]
    share_idx = [TRADE_FIELDS.index(f) for f in share_fields]
    sell_idx = [TRADE_FIELDS.index(f) for f in sell_fields]
    key_idx = [TRADE_FIELDS.index(f) for f in key_fields]

    qk_groups = {
        "rating": ["rating_high", "rating_mid", "rating_low"],
        "etf": ["etf_strong", "etf_related", "etf_approx", "etf_has_track"],
        "sig": ["sig_main", "sig_aux", "sig_special", "sig_backup"],
        "mkt": ["mkt_a", "mkt_hk", "mkt_global", "mkt_industry", "mkt_concept"],
    }
    qk_group_of = {q: g for g, qs in qk_groups.items() for q in qs}
    qk_enum_of = {q: i for g, qs in qk_groups.items() for i, q in enumerate(qs)}

    base_map = {}       # key -> 20 共享值 list
    attr_map = {}       # key -> {group: enum_code}
    variants_map = {}   # (key, mode) -> 8 卖出值 list
    for qk, mk_map in quadrants.items():
        g = qk_group_of.get(qk)
        e = qk_enum_of.get(qk)
        for mode, rows in mk_map.items():
            for r in rows:
                k = tuple(r[i] for i in key_idx)
                if k not in base_map:
                    base_map[k] = [r[i] for i in share_idx]
                if g is not None and g not in attr_map.setdefault(k, {}):
                    attr_map[k][g] = e
                if (k, mode) not in variants_map:
                    variants_map[(k, mode)] = [r[i] for i in sell_idx]

    # base 规范行序: 按 base_key 排序(signal_date 升序为主, 同日按全键)
    base_keys = sorted(base_map)
    n_base = len(base_keys)

    base_out = []
    variants_out = {m: [] for m in SELL_MODES}
    for k in base_keys:
        base_out.append(base_map[k] + [attr_map[k].get(g, -1) for g in qk_groups])
        for m in SELL_MODES:
            # 每基笔×mode 全覆盖(实证 7608×10 零缺失); 未来若某 mode 无有效回测
            # (result None 未 push)则用 None 哨兵, 还原时跳过该基笔该 mode。
            variants_out[m].append(variants_map.get((k, m)))

    return {
        # #222(2026-10-11): 基笔唯一化三表(KELLY_UNIQUE_EXPORT, 默认关)同款撤出每轮必变元数据
        # generated_at/period_cutoffs(与主 trades_output 同族字段, 防口径分叉)。
        "buy_amount": BUY_AMOUNT,
        "modes": list(SELL_MODES),
        "fields": share_fields,
        "variant_fields": sell_fields,
        "base_key_fields": key_fields,
        "qk_groups": qk_groups,
        "n_base": n_base,
        "base": base_out,
        "variants": variants_out,
    }


@evidence_stage(data_root=lambda: ROOT, stage="backtest",
                chain_id="backtest_publish_consume", object_id="backtest_ndo", return_output=True)
def compute():
    """执行完整回测, 返回结果 dict。"""
    from datetime import timedelta
    today = datetime.now()
    PERIODS["y1"]["cutoff"] = (today - timedelta(days=365)).strftime("%Y%m%d")
    PERIODS["y3"]["cutoff"] = (today - timedelta(days=365 * 3)).strftime("%Y%m%d")
    PERIODS["y5"]["cutoff"] = (today - timedelta(days=365 * 5)).strftime("%Y%m%d")
    PERIODS["y10"]["cutoff"] = (today - timedelta(days=365 * 10)).strftime("%Y%m%d")

    # 1. 加载数据
    print("-> 加载 signal_stats.json ...", flush=True)
    signal_stats = _load_signal_stats()
    print(f"   {len(signal_stats)} 个 index_id (含 _updated_at)")

    print("-> 加载 board_etf_map.json ...", flush=True)
    etf_map = _load_board_etf_map()
    best_etf = _build_best_etf(etf_map)
    capture_loaded("board_etf_map", etf_map)
    print(f"   {len(best_etf)} 个指数有 track_score 第一名 ETF")

    # 换标漂移修复: 加载已固化的每信号事件 ETF 选择。board_etf_map 的 best 变更只影响新信号事件,
    # 已固化历史成交保持不变。
    print("-> 加载已固化 ETF 选择 (signal_kelly_etf_freeze.json) ...", flush=True)
    etf_freeze = _load_etf_freeze()
    frozen_prev_count = len(etf_freeze)
    print(f"   {frozen_prev_count} 个信号事件已固化 ETF")

    print("-> 加载 indicators.yaml 市场分类 ...", flush=True)
    market_map = _load_market_map()
    print(f"   {len(market_map)} 个指数有 market 分类")

    # 2. 读买信号
    print("-> 读 signal_daily 买信号 ...", flush=True)
    conn = get_conn()
    buy_rows = conn.execute(
        f"SELECT date, index_id, signal FROM signal_daily "
        f"WHERE signal IN ({','.join('?' * len(BUY_SIGNALS))}) ORDER BY date",
        BUY_SIGNALS,
    ).fetchall()
    # 读卖出信号(sell/sell_stop_loss)时间线, 供 G/H/I 信号驱动卖出模式按指数查后续信号
    sell_rows = conn.execute(
        "SELECT date, index_id, signal FROM signal_daily "
        "WHERE signal IN ('sell','sell_stop_loss') ORDER BY index_id, date"
    ).fetchall()
    sell_timeline = {}
    for _d, _iid, _sig in sell_rows:
        sell_timeline.setdefault(_iid, []).append((_d, _sig))
    # T2 孤儿买事件检测(观测): 取现值表全部 (date,index_id), 用于判「整行缺失」
    _present_di = {(r[0], r[1]) for r in conn.execute(
        "SELECT DISTINCT date, index_id FROM signal_daily")}
    # 加载沪深300 MA60 大盘择时状态(降亏toggle后端注入)
    print("-> 加载 hs300 MA60 大盘择时状态 ...", flush=True)
    market_state, market_dates = _load_market_state(conn)
    print(f"   {len(market_state)} 个交易日有 MA60 状态")
    # 加载沪深300 四档大盘状态(v1.1.2 三键, 注入 market_tier 供前端判定)
    print("-> 加载 hs300 四档大盘状态(v1.1.2)...", flush=True)
    market_tiers = _load_market_tiers(conn)
    print(f"   {len(market_tiers)} 个交易日有四档状态")
    # 加载创业板指(cyb)四档大盘状态(#69 新键 excludeSpecialBearCyb, 注入 market_tier_cyb 供前端判定)
    print("-> 加载 cyb 四档大盘状态(#69)...", flush=True)
    cyb_tiers = _load_market_tiers(conn, index_id='cyb')
    print(f"   {len(cyb_tiers)} 个交易日有 cyb 四档状态")
    capture_sql_rows(conn, "signal_daily", buy_rows, query_scope={"signals": list(BUY_SIGNALS), "columns": ["date", "index_id", "signal"]})
    capture_sql_rows(conn, "signal_daily_sell", sell_rows, query_scope={"signals": ["sell", "sell_stop_loss"], "columns": ["date", "index_id", "signal"]})
    capture_loaded("market_state", (market_state, market_dates, market_tiers, cyb_tiers))
    capture_loaded("backtest_config", {"buy_nextday": KELLY_BUY_NEXTDAY, "asof": KELLY_ASOF,
                   "fees": _KELLY_FEE_CONFIG, "sell_modes": SELL_MODES}, config=True)
    conn.close()
    print(f"   {len(buy_rows)} 条买信号")
    # T2 冻结表孤儿买事件(观测, 默认只打印; 告警由 env 开启)
    # #252 A1 定向补账(2026-10-16 用户拍板): 登记表内的孤儿「入账 + 不再计入告警」(登记=已处置,
    # 防同一批每日重复报; 未登记的新孤儿照常告警 = 真故障判别维度保留)。只补登记键, 不动全局入账源。
    _orphans = _detect_freeze_orphan_buy_events(etf_freeze, _present_di)
    _bf_keys = _load_freeze_backfill_registry()
    _unreg_orphans, _handled_n = _split_registered_orphans(_orphans, _bf_keys)
    _alert_freeze_orphans(_unreg_orphans, handled_n=_handled_n)
    buy_rows = _union_freeze_backfill_rows(buy_rows, etf_freeze, _bf_keys, _present_di)
    # T2 入账源改「冻结表优先」(默认关闭; 开启须用户拍板, §23.7/§5.4⑥)
    if os.environ.get(FREEZE_UNION_ENV, "0") == "1":
        buy_rows = _union_freeze_buy_rows(buy_rows, etf_freeze)
        print(f"   [T2] 冻结表优先入账已启用 -> {len(buy_rows)} 条买信号")

    # 3. 确定需要的 ETF 代码集合, 批量加载价格。注意: 用 _resolve_etf 而非直接 best_etf.get,
    #    这样已固化的历史信号事件用冻结 ETF, 新信号事件就地冻结当前 best。
    # 冻结分时点防御闸(2026-09-18 根治): latest_signal_date = etf_daily 全表最新数据日
    # (与 today_str 语义等价, 但 today_str 依赖价格加载才能算, 而 needed_etfs 收集在价格
    # 加载之前, 故此处用 etf_daily MAX(date) 提前取得)。生产盘后 etf_daily 更新到当天 →
    # 当天新信号 date==latest 允许补冻, 历史信号 date<latest 缺失冻结值则拒绝补冻。
    _etf_latest_ready, _etf_latest_date, _etf_latest_cov = _etf_daily_today_ready()
    latest_signal_date = _etf_latest_date or None
    if latest_signal_date:
        print(f"   冻结分时点防御闸: latest_signal_date={latest_signal_date}(etf_daily MAX)")
    frozen_diagnostic_context = _frozen_missing_context(
        buy_rows, best_etf, etf_freeze, signal_stats, latest_signal_date)
    for _date, iid, _sig in buy_rows:
        _resolve_etf(_date, iid, _sig, best_etf, etf_freeze, latest_signal_date)
    # 先确认持久化选择再加载价格/分类；锁只覆盖保存事务，不覆盖后续计算。
    # 换标漂移修复: 持久化冻结查找表(含本轮新固化), 供下次回测保持历史成交固化。
    try:
        _save_etf_freeze(etf_freeze)
        if frozen_diagnostic_context is not None:
            frozen_diagnostic_context["freeze_persistence"] = {"status": "saved", "count": len(etf_freeze)}
        capture_event("freeze_persisted", count=len(etf_freeze))
        print(f"   ✓ 已固化 {len(etf_freeze)} 个信号事件 -> {_etf_freeze_path()}")
    except OSError as e:
        if frozen_diagnostic_context is not None:
            frozen_diagnostic_context["freeze_persistence"] = {"status": "failed", "error_type": type(e).__name__}
        capture_event("freeze_persist_failed", error_type=type(e).__name__)
        print(f"   ⚠ 冻结表写盘失败(不影响本次回测结果): {e}", file=sys.stderr)

    # 合并可能带入同日已固化变体；重新走同一个resolver确定权威价格集合。
    needed_etfs = set()
    for _date, iid, _sig in buy_rows:
        be, _frozen = _resolve_etf(_date, iid, _sig, best_etf, etf_freeze, latest_signal_date)
        if be:
            needed_etfs.add(be["code"])
    print(f"-> 批量加载 {len(needed_etfs)} 只 ETF 的 accum_nav/open/close ...", flush=True)
    price_map, open_map, close_map, sorted_dates_map = _batch_load_etf_prices(needed_etfs)
    total_price_rows = sum(len(v) for v in price_map.values())
    print(f"   {total_price_rows} 行价格数据")

    # 全局最新数据日(所有ETF最后日期的最大值), 用于持仓中trade预估当前价
    today_str = max((ds[-1] for ds in sorted_dates_map.values() if ds), default=None)
    if today_str:
        print(f"   全局最新数据日 today={today_str}")

    # 4. 逐信号分类 + 10 模式回测(_classify_buy_rows 与盘中增量档共用, 单一实现防漂移 §5.4⑦)
    quadrants, loop_stats = _classify_buy_rows(
        buy_rows, best_etf, etf_freeze, signal_stats, market_map,
        price_map, open_map, close_map, sorted_dates_map, sell_timeline,
        market_state, market_dates, market_tiers, cyb_tiers, today_str,
        latest_signal_date, ma3_tag_fn=_ma3_trade_tag,
    )
    classified = loop_stats["classified"]
    skipped_no_etf = loop_stats["skipped_no_etf"]
    skipped_no_score = loop_stats["skipped_no_score"]
    skipped_no_price = loop_stats["skipped_no_price"]
    frozen_used = loop_stats["frozen_used"]

    print(f"   分类完成: {classified} 信号有有效回测")
    print(f"   跳过: 无ETF映射={skipped_no_etf}, 无评级score={skipped_no_score}, 无ETF价格/未来不足={skipped_no_price}")
    print(f"   换标漂移修复: 使用已固化ETF的信号事件={frozen_used}, 本次新固化={len(etf_freeze) - frozen_prev_count}")
    print(f"   宇宙感知剪枝(v1.1.7): 排除类别信号事件跳过(调用级)={_PRUNED_UNIVERSE_N} "
          f"(冻结穿透路径一并剪除, freeze 文件本体不动)")

    # 冻结分时点漂移根治(2026-09-18): 本轮回测拒绝补冻的历史信号事件(dev sync 拉新 DB 后冻结表
    # 停在旧日期, 首次碰到 9-14~9-17 历史信号)→ --severe 告警, 提醒核查生产冻结流程。
    if _FROZEN_MISSING_EVENTS:
        _alert_frozen_missing(_FROZEN_MISSING_EVENTS, frozen_diagnostic_context)

    # 5. 按周期聚合统计 + trades 列式结构(_build_outputs 与盘中增量档共用, 单一实现防漂移 §5.4⑦)
    output, trades_output = _build_outputs(quadrants)

    return output, trades_output


# ── 盘中增量回测档(--intraday-rerun, 2026-09-08 实施) ────────────────────────
# 背景: 9/7 信号的交易要等 9/8 17:50 全量回测才入账(定价=信号次日开盘价)。用户拍板方向 A:
# 交易日 9:40 开盘后补跑一轮, 用 9/8 真实开盘价提前入账当日信号。核心铁律: 盘中补跑只做加法
# (新增 T 日交易), 绝不覆盖(重算历史)——盘中裸跑全量必污染历史(9/8 占位价 accum_nav=1.5 /
# open=1.49/close=NULL 的 1540 只假价 + 当日盘中临时信号 + index_daily 盘中态, 报告 §1.3)。
# 方案 A(报告 §3 + §6 用户拍板):
#   ① buy_rows 只取 date == T(隔离 T+1 盘中临时信号);
#   ② 价格时间线截断到 <= T(结构性排除 T+1 占位行);
#   ③ T+1 真实开盘价 akshare fund_etf_spot_em 注入 open_map(next_date 键), 买入定价走既有
#      KELLY_BUY_NEXTDAY 口径(信号日 accum_nav × 真实开盘/信号日真实 close), PSEUDO_GAP_EXCLUDE 沿用;
#   ④ 大盘择时天然只用 <= T 态(_is_market_bull/_market_tier_at 的 bisect_right 保证);
#   ⑤ 冻结表只读不持久化(防污染);
#   ⑥ 产物独立 signal_kelly_trades_intraday.json / signal_kelly_backtest_intraday.json,
#      不覆盖主档; 17:50 全量回测照常, 前端 17:50 后以全量版为准。

def _main_pre_date_hash(trades_path, signal_date_str):
    """主档 signal_kelly_trades.json 中 signal_date < signal_date_str 的交易哈希(对账机检基线)。

    盘中增量档生成时记录, 对账机检(--intraday-verify)时重算比对, 漂移即 FAIL——
    防止主档历史已变(冻结/宇宙/口径变更)而盘中视图仍基于旧基线发布(§5.4⑦ 同构对账)。
    """
    if not trades_path or not os.path.exists(trades_path):
        return None
    with open(trades_path, encoding="utf-8") as f:
        data = json.load(f)
    fields = data.get("fields", [])
    try:
        sig_i = fields.index("signal_date")
    except ValueError:
        return None
    rows = []
    for qk, mk_map in data.get("quadrants", {}).items():
        for mk, arr in mk_map.items():
            for r in arr:
                if r[sig_i] < signal_date_str:
                    rows.append((qk, mk, tuple(r)))
    import hashlib
    rows.sort()
    return hashlib.sha256(
        json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def compute_intraday(signal_date_str, main_trades_path):
    """盘中增量回测: 只处理 signal_date_str(T 日)当日买信号, 产出独立盘中交易/统计结构。

    main_trades_path: 主档 signal_kelly_trades.json(用于记录 pre-T 哈希对账基线,
    不收 pre-T 主档交易本身——盘中档结构上零历史, 只含 T 日交易)。
    数据就绪闸: akshare 取不到真实开盘价 -> raise RuntimeError(调用方转退出码 5)。
    返回 (trades_data, stats_data), trades_data 带 intraday 元信息(rerun_date/main_pre_date_hash/
    next_open_date/price_basis), 供前端盘中视图识别与对账机检使用。
    """
    from datetime import timedelta
    today = datetime.now()
    PERIODS["y1"]["cutoff"] = (today - timedelta(days=365)).strftime("%Y%m%d")
    PERIODS["y3"]["cutoff"] = (today - timedelta(days=365 * 3)).strftime("%Y%m%d")
    PERIODS["y5"]["cutoff"] = (today - timedelta(days=365 * 5)).strftime("%Y%m%d")
    PERIODS["y10"]["cutoff"] = (today - timedelta(days=365 * 10)).strftime("%Y%m%d")

    print("=" * 60)
    print("盘中增量回测档(intraday-rerun)")
    print(f"ROOT = {ROOT}")
    print(f"信号日 T = {signal_date_str}")
    print("=" * 60, flush=True)

    # 1. 加载(与 compute 同源: signal_stats/board_etf_map/freeze/market_map)
    signal_stats = _load_signal_stats()
    etf_map = _load_board_etf_map()
    best_etf = _build_best_etf(etf_map)
    etf_freeze = _load_etf_freeze()
    market_map = _load_market_map()

    # 2. 读 T 日买信号(隔离 T+1 盘中临时信号) + 卖出信号时间线截断到 <= T
    conn = get_conn()
    ph = ",".join("?" * len(BUY_SIGNALS))
    buy_rows = conn.execute(
        f"SELECT date, index_id, signal FROM signal_daily "
        f"WHERE date = ? AND signal IN ({ph}) ORDER BY date",
        (signal_date_str, *BUY_SIGNALS),
    ).fetchall()
    sell_rows = conn.execute(
        "SELECT date, index_id, signal FROM signal_daily "
        "WHERE signal IN ('sell','sell_stop_loss') AND date <= ? ORDER BY index_id, date",
        (signal_date_str,),
    ).fetchall()
    sell_timeline = {}
    for _d, _iid, _sig in sell_rows:
        sell_timeline.setdefault(_iid, []).append((_d, _sig))
    # 大盘择时: hs300 MA60 + 四档 + cyb 四档(_is_market_bull/_market_tier_at 只取 <= T 态)
    market_state, market_dates = _load_market_state(conn)
    market_tiers = _load_market_tiers(conn)
    cyb_tiers = _load_market_tiers(conn, index_id='cyb')
    # #252 A1 定向补账用: 盘中档只判 T 日范围内的「(date,index_id) 整行缺失」
    _present_di_t = {(r[0], r[1]) for r in conn.execute(
        "SELECT DISTINCT date, index_id FROM signal_daily WHERE date = ?", (signal_date_str,))}
    conn.close()
    print(f"   T 日买信号 {len(buy_rows)} 条; 卖出信号时间线 {sum(len(v) for v in sell_timeline.values())} 条", flush=True)
    # #252 A1 定向补账(盘中档): 只补「信号日 == T」的登记孤儿, 保持盘中档「零历史、只含 T 日交易」不变量;
    # 目的 = T 日本身是孤儿的买事件在主档(全量补账)与盘中档两处一致(§22 多展示位一致)。
    _bf_keys_t = {k for k in _load_freeze_backfill_registry() if k.startswith(signal_date_str + "|")}
    buy_rows = _union_freeze_backfill_rows(buy_rows, etf_freeze, _bf_keys_t, _present_di_t)
    if not buy_rows:
        print("   ⚠ T 日无买信号, 盘中档产物为空结构(前端无盘中视图, 正常)", file=sys.stderr)

    # 3. 需要的 ETF + 批量价格(截断到 <= T, 结构性排除 T+1 占位行)
    # 冻结分时点防御闸(2026-09-18): 盘中档 buy_rows 全是 T 日信号, latest_signal_date = T
    # (signal_date_str, 允许 T 日当天信号补冻/返回冻结值; 绝不能用盘中 today_str——那是注入
    # T+1 真实开盘后的 next_date, 会让所有 T 日信号 date < latest 被当作"历史信号"拒绝)。
    latest_signal_date = signal_date_str
    needed_etfs = set()
    for _date, iid, _sig in buy_rows:
        be, _frozen = _resolve_etf(_date, iid, _sig, best_etf, etf_freeze, latest_signal_date)
        if be:
            needed_etfs.add(be["code"])
    print(f"-> 批量加载 {len(needed_etfs)} 只 ETF 价格 ...", flush=True)
    price_map, open_map, close_map, sorted_dates_map = _batch_load_etf_prices(needed_etfs)
    for c in needed_etfs:
        price_map[c] = {d: v for d, v in price_map.get(c, {}).items() if d <= signal_date_str}
        open_map[c] = {d: v for d, v in open_map.get(c, {}).items() if d <= signal_date_str}
        close_map[c] = {d: v for d, v in close_map.get(c, {}).items() if d <= signal_date_str}
        sorted_dates_map[c] = sorted(price_map[c].keys())

    # 4. akshare 真实开盘价注入(数据就绪闸, #254 放宽方案 A: 逐码分类 + 日级 (R,D) 粗闸 + 豁免)
    print("-> akshare fund_etf_spot_em 拉真实开盘价(数据就绪闸) ...", flush=True)
    # next_date = 执行日 today, 与下方注入 open_map 的键同源(2026-09-19 F4 同类面补齐:
    # 传 expect_date=next_date 走数据日期新鲜度校验 fail-closed, 防 9:40 拉到昨日快照
    # 把昨开价当今日价注入 open_map)。
    next_date = datetime.now().strftime("%Y%m%d")
    real_opens, zero_volume_codes, gate_meta = _fetch_intraday_open_prices(needed_etfs, expect_date=next_date)
    missing_keys = sorted(set(needed_etfs) - set(real_opens))
    # #254 接口补丁(冻结): 未定价码 + 其中「09:40 前零成交」子集(见 _unpriced_subsets docstring)
    unpriced_codes, unpriced_zero_volume_codes = _unpriced_subsets(missing_keys, zero_volume_codes)
    # P0 逐码分类(绝对前置): 全部缺口码 → zero_volume(可证实当日零成交, 09:40 前) / unfetchable(取不到)
    zv_set = set(zero_volume_codes)
    _gate_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    code_infos = []
    for c in missing_keys:
        if c in zv_set:
            code_infos.append({"code": c, "class": "zero_volume",
                               "evidence": "两源之一可证实当日[30]时间戳且今开<=0(09:40 前零成交)", "ts": _gate_ts})
        else:
            code_infos.append({"code": c, "class": "unfetchable",
                               "evidence": "两源均不可证实当日开盘价(取不到)", "ts": _gate_ts})
    # P1 豁免 / P2 单日闸 / P3 累计闸: 与 decider CLI **同一函数**(mutate=False 只读算, 状态落账/告警归 decider)
    _gate_state, _gate_state_ok = _gate_load_state()
    gate_report = {
        "run_date": next_date,
        "target_count": len(needed_etfs),
        "missing_count": len(missing_keys),
        "ratio": 0.0,
        "main_source_ok": bool(gate_meta.get("main_source_ok")),
        "fallback_used": bool(gate_meta.get("fallback_used")),
        "codes": code_infos,
        "exempted": [],
        "verdict": "",
        # #254 接口补丁(冻结): 未定价全集 + 「09:40 前零成交」子集(见 _unpriced_subsets)
        "unpriced_codes": unpriced_codes,
        "unpriced_zero_volume_codes": unpriced_zero_volume_codes,
    }
    _gate_dec = _gate_evaluate(gate_report, _gate_state, datetime.now(), mutate=False, state_ok=_gate_state_ok)
    gate_report["exempted"] = _gate_dec["exempted"]
    gate_report["ratio"] = _gate_dec["ratio"]
    gate_report["verdict"] = _gate_dec["verdict"]
    # #254 P2b 绝对量闸留痕(2026-10-12 用户拍板, 方案 A): 全零成交面标记 + 码表(目标数见 target_count)。
    # 由 decider 同一 evaluate() 判定(单一事实源), 此处仅落盘留痕, 不重复实现判据(§5.4⑦ 零漂移)。
    gate_report["all_zero_volume"] = bool(_gate_dec.get("all_zero_volume"))
    gate_report["all_zero_volume_codes"] = _gate_dec.get("all_zero_volume_codes", [])
    _gate_write_report(gate_report)
    print(f"   [就绪闸] target={gate_report['target_count']} missing={gate_report['missing_count']} "
          f"zero_volume={len(zero_volume_codes)} unfetchable_未豁免={len(_gate_dec['unfetchable_not_exempted'])} "
          f"ratio={_gate_dec['ratio']:.1%} verdict={_gate_dec['verdict']} exempted={_gate_dec['exempted']} "
          f"all_zero_volume={_gate_dec['all_zero_volume']}", flush=True)
    if _gate_dec["verdict"] == "abort":
        raise RuntimeError(
            f"数据就绪闸 FAIL(单日 >R): {len(_gate_dec['unfetchable_not_exempted'])} 只未豁免取不到开盘价 / "
            f"target {gate_report['target_count']} (ratio={_gate_dec['ratio']:.1%} > R=15%): "
            f"{_gate_dec['unfetchable_not_exempted'][:10]}"
        )
    print(f"   注入 {next_date} 真实开盘价 {len(real_opens)} 只(未定价 {len(missing_keys)} 只)", flush=True)
    for c, op in real_opens.items():
        open_map[c][next_date] = op
        # 当前价估值: next_date 开盘的 accum_nav 等价值(供持仓中 current_price 用,
        # 使盘中视图 P&L 锚定"开盘买入"而非 T 日收盘, 避免开盘买入却按昨收估值的假亏)
        sig_close = close_map[c].get(signal_date_str)
        sig_nav = price_map[c].get(signal_date_str)
        if sig_close and sig_close > 0 and sig_nav and sig_nav > 0:
            price_map[c][next_date] = sig_nav * (op / sig_close)
        if next_date not in sorted_dates_map[c]:
            sorted_dates_map[c].append(next_date)
            sorted_dates_map[c].sort()

    # 全局数据日(注入后 = next_date, 供持仓中 trade 预估当前价 + hold_days 计交易日)
    today_str = max((sorted_dates_map[c][-1] for c in sorted_dates_map if sorted_dates_map[c]), default=None)
    if today_str:
        print(f"   盘中档 today={today_str}(注入 {next_date} 后)")

    # 5. 分类 + 聚合(与全量档同一 _classify_buy_rows/_build_outputs, 单一实现防漂移)
    quadrants, loop_stats = _classify_buy_rows(
        buy_rows, best_etf, etf_freeze, signal_stats, market_map,
        price_map, open_map, close_map, sorted_dates_map, sell_timeline,
        market_state, market_dates, market_tiers, cyb_tiers, today_str,
        latest_signal_date, ma3_tag_fn=_ma3_trade_tag,
    )
    print(f"   盘中档分类完成: {loop_stats['classified']} 信号有有效回测 / {loop_stats['skipped_no_price']} 跳过(T+1 无价或伪跳空)")
    output, trades_output = _build_outputs(quadrants)

    # 6. 盘中档元信息 + pre-T 主档哈希对账基线(不持久化 freeze, 见模块注释 ⑤)
    pre_hash = _main_pre_date_hash(main_trades_path, signal_date_str)
    trades_output["intraday"] = {
        "mode": "intraday",
        "rerun_date": signal_date_str,
        "next_open_date": next_date,
        "price_basis": "next_day_open_akshare_spot",
        "main_pre_date_hash": pre_hash,
        # #254 接口补丁(冻结): 未定价代码(09:40 前零成交 / 已豁免取不到 → 未计入买价基准)
        #   unpriced_codes = 全部未定价;unpriced_zero_volume_codes = 其中「09:40 前零成交」子集
        "unpriced_codes": unpriced_codes,
        "unpriced_zero_volume_codes": unpriced_zero_volume_codes,
        "note": "盘中增量档: 只含 T 日信号新增交易, 定价=信号日 accum_nav × (T+1 真实开盘 / T 日真实 close), "
                "历史交易零改动; 17:50 全量回测后以全量版为准",
    }
    output["intraday"] = dict(trades_output["intraday"])
    return trades_output, output


def verify_intraday(intraday_path, rerun_date, main_trades_path):
    """盘中增量档对账机检(§5.4⑦ 同构对账; FAIL -> 退出码 3, 不发布盘中视图)。

    ① 结构性: 盘中档所有交易 signal_date == rerun_date(零历史/零 T+1 盘中信号);
    ② 主档漂移: 当前主档 signal_kelly_trades.json 的 pre-T 交易哈希 == 盘中档生成时记录
       (intraday.main_pre_date_hash), 不一致=主档历史已变, 盘中视图基线过时, 不发布。
    """
    problems = []
    if not os.path.exists(intraday_path):
        print(f"✗ 对账机检 FAIL: 盘中档文件不存在: {intraday_path}", file=sys.stderr)
        return 3
    with open(intraday_path, encoding="utf-8") as f:
        data = json.load(f)
    fields = data.get("fields", [])
    if "signal_date" not in fields:
        print("✗ 对账机检 FAIL: 盘中档缺 fields.signal_date", file=sys.stderr)
        return 3
    sig_i = fields.index("signal_date")
    n_total = 0
    bad_dates = set()
    for _qk, mk_map in data.get("quadrants", {}).items():
        for _mk, arr in mk_map.items():
            for r in arr:
                n_total += 1
                if str(r[sig_i]) != str(rerun_date):
                    bad_dates.add(str(r[sig_i]))
    print(f"   对账①结构性: {n_total} 行全部 signal_date=={rerun_date}"
          + ("" if not bad_dates else f" FAIL(含 {sorted(bad_dates)[:5]})"), flush=True)
    if bad_dates:
        problems.append(f"含非 {rerun_date} 的 signal_date: {sorted(bad_dates)[:5]}")

    rec = data.get("intraday", {}).get("main_pre_date_hash") if isinstance(data.get("intraday"), dict) else None
    cur = _main_pre_date_hash(main_trades_path, rerun_date)
    drift = (rec and cur and rec != cur) or (not rec or not cur)
    print(f"   对账②主档漂移: pre-T 哈希 {'PASS' if rec and cur and rec == cur else 'FAIL'}(盘中记录={rec is not None}, 当前={cur is not None})", flush=True)
    if rec and cur and rec != cur:
        problems.append("主档 pre-T 交易哈希漂移(主档历史已变, 盘中视图基线过时)")
    elif not rec or not cur:
        problems.append(f"主档 pre-T 哈希缺失(盘中记录={rec is not None}, 当前={cur is not None})")
    if problems:
        for p in problems:
            print(f"✗ 对账机检 FAIL: {p}", file=sys.stderr)
        return 3
    print("✓ 盘中增量档对账机检 PASS")
    return 0


def _cleanup_stale_tmp(parts_dir, keep_names):
    """导出完成后清理目录里非本批产物的 .tmp 残留(codex-002 high): 历史中断遗留的
    半截 tmp 不再被误当分片; 本批 tmp 已由 atomic_write_text 的 finally 自清, 此处兜底历史残留。

    codex004 P3: 并发误删防护——atomic_write_text 的 tmp 名含写入进程 pid
    ({path}.{pid}.{rand}.tmp), 解析出 pid 仍存活 = 另一导出进程正在写该 tmp,
    跳过不删(pid 复用导致误判存活只是残留多留一轮, 无害; zombie 同理延迟清理)。
    """
    n = 0
    for fn in os.listdir(parts_dir):
        if fn.endswith(".tmp") and fn not in keep_names:
            stem = fn[:-4].rsplit(".", 2)  # [path..., pid, rand]
            if len(stem) == 3 and stem[1].isdigit():
                try:
                    os.kill(int(stem[1]), 0)  # 信号 0 只探测存在性
                    continue  # 存活(含 EPERM 场景单独捕), 正在被写, 跳过
                except ProcessLookupError:
                    pass  # 写入进程已死, 属可清历史残留
                except PermissionError:
                    continue  # 存活但属其他用户, 保守跳过
                except OSError:
                    pass
            try:
                os.remove(os.path.join(parts_dir, fn))
                n += 1
            except OSError:
                pass
    if n:
        print(f"✓ 清理历史 .tmp 残留 {n} 个")


def _trades_parts_dir(trades_path):
    """分片导出目录(#91 2026-09-06 双口径): 由 trades 文件名派生, 与口径一一对应。
    - signal_kelly_trades.json        → signal_kelly_trades_parts/        (next_day_open 默认)
    - signal_kelly_trades_sdc.json    → signal_kelly_trades_sdc_parts/    (signal_day_close 对比档)
    原硬编码 signal_kelly_trades_parts 会让当日收盘口径重跑时覆盖次日开盘分片(§22 双产物混版事故)。
    """
    trades_base = os.path.splitext(os.path.basename(trades_path))[0]
    return os.path.join(os.path.dirname(trades_path), trades_base + "_parts")


def _export_trades_parts(trades_data, trades_path):
    """追加分片导出(2026-08-22 首页模拟回测弹窗提速): 同目录 <trades_base>_parts/ 下
    - recent.json: signal_date 最近 N 天热区片(N 自适应从 [120,90,60] 选第一个序列化 <=3MB 的窗口;
      首页弹窗打开只拉这一片秒开)
    - t{YYYY}.json: 按 signal_date 年份切片(空年份不出文件; 弹窗超出热区时按年并行拉)

    每片结构 = {fields,quadrants}(#219 治本 2026-10-06: 撤出每轮必变的生成器元数据
    generated_at/buy_amount/period_cutoffs, 详见 _dump 内注释与 docs/ops/219-parts-metadata-fix-20261006.md),
    quadrants[qk][mk] 只含属于该片/该窗口的行(空 qk 整键省略)。前端两策略互斥取用
    (热区内只用 recent / 超出只用年片), 拼接不会重复计数。
    全量 signal_kelly_trades.json 结构由 _build_outputs 决定(lab.js 凯利区依赖 + §23.7 冻结契约;
    #222 2026-10-11 已撤出顶层每轮必变元数据 generated_at/period_cutoffs, 见该函数注释),
    本函数只在 main() 末尾追加调用。分片不生成 .gz(前端 fetchJSON 全走 .json, CF 自动 br)。
    """
    from datetime import datetime as _dt, timedelta as _td

    parts_dir = _trades_parts_dir(trades_path)
    fields = trades_data["fields"]
    sig_i = fields.index("signal_date")

    def _dump(name, rows_by_qm):
        # #219 治本(2026-10-06): 分片文件**只含数据本体**(fields+quadrants), 撤出三个「每轮必变」
        # 的生成器元数据 generated_at/period_cutoffs/buy_amount。
        # 根因: 上传链按 B 档结构化指纹(剔除这三字段)判「内容没变→跳过」, 而 verify-r2 按**整文件
        # md5** 对账; export 每轮重写这三字段 ⇒ 整文件 md5 每轮都变 ⇒ verify 每轮必然全量「对不上」
        # ⇒ 每轮补传整目录(~179MB/轮 × 5~7 轮/天 ≈ 0.9~1.2GB/天跨境); 而数据本体其实零变化。
        # 三字段前端/后端/脚本**零消费**(见 docs/ops/219-parts-metadata-fix-20261006.md 穷举清单):
        #   - generated_at = 生成时刻(可观测性由全量 trades 的 mtime 承担, 本片无需;#222 起全量 trades 亦已撤该键)
        #   - period_cutoffs = 滚动日期切点(前端读的是 signal_kelly_backtest.json 的 config.period_cutoffs)
        #   - buy_amount = 常量(前端 td.buy_amount 恒 undefined, 一律回退 data.config.buy_amount)
        # 撤出后整文件内容 ≡ B 档指纹(见 upload_r2._kelly_parts_md5)⇒ 两把尺子合流: 本体不变则
        # 上传链跳过且 verify 0 补传; 本体真变/R2 被破坏或丢失 ⇒ 两处都照旧发现并补传(判别力不降)。
        # sort_keys=True: 让文件字节规范化, 与 _kelly_parts_md5 的 sort_keys 序列化逐字节一致
        # (file_md5 ≡ B 档指纹, 杜绝「内容同但键序不同」造成的残余代差)。
        shard = {
            "fields": fields,
            "quadrants": {},
        }
        n = 0
        for qk, mk_map in rows_by_qm.items():
            if not mk_map:
                continue
            shard["quadrants"][qk] = {}
            for mk, rows in mk_map.items():
                if rows:
                    shard["quadrants"][qk][mk] = rows
                    n += len(rows)
        payload = json.dumps(shard, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        # codex-002 high: 分片原子写——同目录唯一 .tmp + flush + fsync + os.replace,
        # 防进程中断/并发写把半截 JSON 留在最终文件被前端 fetch 到(解析炸/旧数据混版)
        capture_write(atomic_write_text, os.path.join(parts_dir, name), payload)
        return len(payload), n

    # 全量行按 (qk, mk) 分组引用(不拷贝行内容, 切片只筛引用)
    grouped = {}
    all_rows = []
    for qk, mk_map in trades_data.get("quadrants", {}).items():
        for mk, arr in mk_map.items():
            grouped[(qk, mk)] = arr
            all_rows.extend(arr)
    if not all_rows:
        print("⚠ 分片导出跳过: 无交易记录")
        return

    max_date = max(r[sig_i] for r in all_rows)
    max_d = _dt.strptime(max_date, "%Y%m%d")

    os.makedirs(parts_dir, exist_ok=True)

    def _rows_in_window(cut):
        rows_by_qm = {}
        cnt = 0
        for (qk, mk), arr in grouped.items():
            sel = [r for r in arr if r[sig_i] >= cut]
            if sel:
                rows_by_qm.setdefault(qk, {})[mk] = sel
                cnt += len(sel)
        return rows_by_qm, cnt

    # recent 热区片: 窗口自适应(目标<=2MB, 硬上限3MB; 2026-08-21 实测 120天≈4.6MB/90天≈3.4MB,
    # 故从大到小选第一个 <=3MB 的窗口, 保证弹窗首开秒开)
    recent_done = False
    for win in (120, 90, 60):
        cut = (max_d - _td(days=win)).strftime("%Y%m%d")
        rows_by_qm, cnt = _rows_in_window(cut)
        size, _n = _dump("_probe.json", rows_by_qm)
        probe = os.path.join(parts_dir, "_probe.json")
        if size <= 3 * 1024 * 1024:
            os.replace(probe, os.path.join(parts_dir, "recent.json"))
            print(f"✓ 分片 recent.json ({win}天窗口, {cnt} 行, {size / 1024:.1f} KB)")
            recent_done = True
            break
        os.remove(probe)
    if not recent_done:
        # 兜底: 全超限也落 60 天最小片(前端另有全量兜底链路)
        cut = (max_d - _td(days=60)).strftime("%Y%m%d")
        rows_by_qm, cnt = _rows_in_window(cut)
        size, _n = _dump("recent.json", rows_by_qm)
        print(f"✓ 分片 recent.json (60天兜底, {cnt} 行, {size / 1024:.1f} KB)")

    # 记录 recent 热区边界(供分片唯一化三表复用同窗, L42 步2 Phase1)
    recent_rows = rows_by_qm
    recent_cut = cut

    # 年份切片(空年份不出文件; 用 id(row) 集合按年筛引用)
    by_year = {}
    for r in all_rows:
        by_year.setdefault(r[sig_i][:4], set()).add(id(r))
    total_size = 0
    for y in sorted(by_year):
        ids = by_year[y]
        rows_by_qm = {}
        cnt = 0
        for (qk, mk), arr in grouped.items():
            sel = [r for r in arr if id(r) in ids]
            if sel:
                rows_by_qm.setdefault(qk, {})[mk] = sel
                cnt += len(sel)
        size, _n = _dump(f"t{y}.json", rows_by_qm)
        total_size += size
        print(f"✓ 分片 t{y}.json ({cnt} 行, {size / 1024:.1f} KB)")
    # 分片唯一化三表导出(L42 数据瘦身步2 Phase1, 2026-09-20; KELLY_UNIQUE_EXPORT=1 才触发,
    # 开关关=完全不生成, 现有分片零变化)。旧 quadrants 分片照旧生成不受影响。
    if KELLY_UNIQUE_EXPORT:
        try:
            _export_unique_parts(parts_dir, recent_rows, recent_cut, by_year, grouped)
        except Exception as e:  # noqa: BLE001
            print(f"⚠ 分片唯一化三表导出失败(不影响全量/分片产物): {type(e).__name__}: {e}",
                  file=sys.stderr)

    print(f"✓ 分片导出完成: {parts_dir} ({len(by_year)} 个年片 + recent)")
    _cleanup_stale_tmp(parts_dir, keep_names=set())


def _export_unique_parts(parts_dir, recent_rows, recent_cut, by_year, grouped):
    """分片唯一化三表导出(L42 数据瘦身步2 Phase1, 2026-09-20; KELLY_UNIQUE_EXPORT=1 时由
    _export_trades_parts 调用, 开关关=本函数完全不触发)。

    与全量唯一化三表同构(schema 见 docs/kelly/analysis/kelly-unique-schema-20260920.md §二):
    每片独立 = {base 主表 + variants 变体表 + qk_groups 归属}, 由 _build_unique_tables 对
    该片 quadrants 直接生成——字段划分(20 共享/8 卖出)/基笔键(signal_date|index_id|signal|
    buy_date|etf_code)/qk 归属枚举全部复用步1 结论, 不重新发明(一致性)。
    切法 = 按基笔 signal_date, 变体行跟着基笔走:
      unique_recent.json : signal_date >= recent_cut 的基笔(与 quadrants recent.json 同窗)
      unique_t{YYYY}.json: signal_date 年份 = YYYY 的基笔(与 quadrants t{YYYY}.json 同界)
    产物放同一 parts 目录与旧 quadrants 分片并存; 空片不出文件(与 quadrants 分片同策略)。
    还原规则(对每片三表重建 == 原分片 quadrants 逐位)与对账脚本见
    scripts/check_kelly_unique_parts_restore.py。
    """
    def _dump_unique(name, quadrants):
        if not any(mk for mk in quadrants.values()):
            return 0
        uniq = _build_unique_tables(quadrants)
        payload = json.dumps(uniq, ensure_ascii=False, separators=(",", ":"))
        capture_write(atomic_write_text, os.path.join(parts_dir, name), payload)
        return len(payload)

    total_size = 0
    n_recent = sum(len(rows) for mk in recent_rows.values() for rows in mk.values())
    if n_recent:
        total_size += _dump_unique("unique_recent.json", recent_rows)
    n_year_files = 0
    for y in sorted(by_year):
        ids = by_year[y]
        rows_by_qm = {}
        cnt = 0
        for (qk, mk), arr in grouped.items():
            sel = [r for r in arr if id(r) in ids]
            if sel:
                rows_by_qm.setdefault(qk, {})[mk] = sel
                cnt += len(sel)
        if cnt:
            total_size += _dump_unique(f"unique_t{y}.json", rows_by_qm)
            n_year_files += 1
    print(f"✓ 分片唯一化三表导出: {parts_dir} (unique_recent + {n_year_files} 个年片, "
          f"{total_size / 1024:.1f} KB 累计)")


@evidence_stage(data_root=lambda: ROOT, stage="backtest",
                chain_id="backtest_publish_consume", object_id="backtest_parts_and_consumer")
def main():
    parser = argparse.ArgumentParser(description="信号凯利回测")
    parser.add_argument("--output", default=None, help="输出 JSON 路径(默认 static-site/data/signal_kelly_backtest.json)")
    parser.add_argument("--trades-output", default=None, help="交易记录 JSON 路径(默认 static-site/data/signal_kelly_trades.json)")
    parser.add_argument("--skip-parts", action="store_true", help="跳过分片导出(signal_kelly_trades_parts/, 默认生成)")
    parser.add_argument("--intraday-rerun", default=None, metavar="DATE",
                        help="盘中增量回测档: 只处理指定 T 日(YYYYMMDD)买信号, akshare 注入 T+1 真实开盘价, 产物独立 "
                             "(signal_kelly_trades_intraday.json / signal_kelly_backtest_intraday.json), 不覆盖主档")
    parser.add_argument("--intraday-verify", default=None, metavar="FILE",
                        help="盘中增量档对账机检(结构性 signal_date==T + 主档 pre-T 哈希漂移), FAIL 退出码 3")
    parser.add_argument("--rerun-date", default=None, metavar="DATE",
                        help="--intraday-verify 的 T 日(YYYYMMDD)")
    parser.add_argument("--intraday-main", default=None, metavar="FILE",
                        help="--intraday-verify 对账用主档交易文件(默认 static-site/data/signal_kelly_trades.json)")
    parser.add_argument("--intraday-outdir", default=None, metavar="DIR",
                        help="--intraday-rerun 产物目录(默认 主档同目录=static-site/data/)")
    args = parser.parse_args()

    output_path = args.output or os.path.join(ROOT, "static-site", "data", "signal_kelly_backtest.json")
    trades_path = args.trades_output or os.path.join(os.path.dirname(output_path), "signal_kelly_trades.json")

    # ── 盘中增量回测档(--intraday-rerun / --intraday-verify) ─────────────────
    if args.intraday_rerun:
        out_dir = args.intraday_outdir or os.path.dirname(trades_path)
        intraday_trades_path = os.path.join(out_dir, "signal_kelly_trades_intraday.json")
        intraday_stats_path = os.path.join(out_dir, "signal_kelly_backtest_intraday.json")
        try:
            trades_data, stats_data = compute_intraday(args.intraday_rerun, trades_path)
        except RuntimeError as e:
            print(f"✗ 数据就绪闸 FAIL: {e}", file=sys.stderr)
            sys.exit(5)
        os.makedirs(out_dir, exist_ok=True)
        # 盘中档同原子写(2026-09-21 同类错误面: 原 open(w)+json.dump 被杀留半截)
        capture_write(atomic_write_text, intraday_trades_path, json.dumps(trades_data, ensure_ascii=False, separators=(",", ":")))
        capture_write(atomic_write_text, intraday_stats_path, json.dumps(stats_data, ensure_ascii=False, separators=(",", ":")))
        t_size = os.path.getsize(intraday_trades_path)
        total_trades = sum(len(v) for q in trades_data.get("quadrants", {}).values() for v in q.values())
        print(f"\n✓ 盘中交易记录: {intraday_trades_path} ({t_size} bytes, {total_trades} 行)")
        print(f"✓ 盘中统计: {intraday_stats_path} ({os.path.getsize(intraday_stats_path)} bytes)")
        return

    if args.intraday_verify:
        if not args.rerun_date:
            print("✗ --intraday-verify 必须带 --rerun-date DATE", file=sys.stderr)
            sys.exit(2)
        main_trades = args.intraday_main or trades_path
        rc = verify_intraday(args.intraday_verify, args.rerun_date, main_trades)
        sys.exit(rc)

    print("=" * 60)
    print("信号凯利回测: 16象限 × 11模式 × 5周期")
    print(f"ROOT = {ROOT}")
    print(f"输出 = {output_path}")
    print(f"交易记录 = {trades_path}")
    print("=" * 60)

    # 生产时序衔接: 主档回测必须先消费真实 etf_daily 当日收盘价才生成。
    # 未就绪(当日真实 close 覆盖率 < 95%, 含盘中占位假数据)时跳过本次生成, 保留现有产物,
    # 等 etf backfill 兜底(21:30 deploy)自然重跑。禁止用占位假数据覆盖好产物。
    ready, _md, _cov = _etf_daily_today_ready()
    if not ready:
        print(
            f"⏸ etf_daily 最新数据日 {_md} 真实 close 覆盖率 {_cov:.1%} < 95%, "
            "当日收盘价未就绪(含盘中占位假数据), 跳过本次主档回测生成(保留现有产物)。"
            "将由 etf backfill 兜底 deploy 在收盘价落库后自然重跑正确生成。",
            file=sys.stderr,
        )
        sys.exit(0)

    try:
        data, trades_data = compute()
    except _FreezePersistenceError as e:
        # 顶层 stderr 保持明文可读(运维/测试按中文关键词定位);消息内部键名已 !a 安全化
        print(f"✗ 冻结持久化 FAIL: {e}", file=sys.stderr)
        sys.exit(6)

    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    # 原子写(2026-09-21 生产事故根治): 原 open(w)+json.dump 进程被杀留半截 JSON(32MB
    # 半截 signal_kelly_trades.json), atomic_write_text = 同目录 tmp + fsync + os.replace 全有或全无。
    capture_write(atomic_write_text, output_path, json.dumps(data, ensure_ascii=False, separators=(",", ":")))

    size = os.path.getsize(output_path)
    print(f"\n✓ 输出: {output_path} ({size} bytes = {size / 1024:.1f} KB)")

    # 交易记录文件(列式存储, all 周期全量), 同原子写
    capture_write(atomic_write_text, trades_path, json.dumps(trades_data, ensure_ascii=False, separators=(",", ":")))
    t_size = os.path.getsize(trades_path)
    total_trades = sum(len(v) for q in trades_data.get("quadrants", {}).values() for v in q.values())
    print(f"✓ 交易记录: {trades_path} ({t_size} bytes = {t_size / 1024:.1f} KB, {total_trades} 笔)")

    # 分片导出(首页模拟回测弹窗提速, 2026-08-22 追加; --skip-parts 可跳过; 失败不影响全量文件)
    if not args.skip_parts:
        try:
            _export_trades_parts(trades_data, trades_path)
        except Exception as e:  # noqa: BLE001
            print(f"⚠ 分片导出失败(不影响全量文件): {type(e).__name__}: {e}", file=sys.stderr)

    # 生成 .gz
    import gzip
    for p in [output_path, trades_path]:
        gz_path = p + ".gz"
        with open(p, "rb") as src, gzip.open(gz_path, "wb") as dst:
            dst.write(src.read())
        print(f"✓ gzip: {gz_path} ({os.path.getsize(gz_path)} bytes)")

    # 基笔唯一化三表导出(L42 数据瘦身步1, 2026-09-20; 开关 KELLY_UNIQUE_EXPORT 默认关; 纯新增不消费)。
    # 双口径各自生成: 主档 signal_kelly_trades_unique.json / sdc signal_kelly_trades_sdc_unique.json
    # (由 trades_path 文件名派生, 与 _trades_parts_dir 双口径命名同思路, 基笔数不等不共用)。
    # 失败不影响主产物(与分片导出同策略, 三表是后续步的待消费增量)。
    if KELLY_UNIQUE_EXPORT:
        try:
            unique_path = os.path.splitext(trades_path)[0] + "_unique.json"
            unique_data = _build_unique_tables(trades_data["quadrants"])
            capture_write(atomic_write_text, unique_path, json.dumps(unique_data, ensure_ascii=False, separators=(",", ":")))
            u_size = os.path.getsize(unique_path)
            print(f"✓ 基笔唯一化三表: {unique_path} ({u_size} bytes = {u_size / 1024:.1f} KB, "
                  f"base={unique_data['n_base']} × 10mode)")
            gz_path = unique_path + ".gz"
            with open(unique_path, "rb") as src, gzip.open(gz_path, "wb") as dst:
                dst.write(src.read())
            print(f"✓ gzip: {gz_path} ({os.path.getsize(gz_path)} bytes)")
        except Exception as e:  # noqa: BLE001
            print(f"⚠ 基笔唯一化三表导出失败(不影响主产物): {type(e).__name__}: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
