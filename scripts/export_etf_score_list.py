#!/usr/bin/env python3
"""P1-新-C §ETF 买卖清单 AI评分 tab(阶段2: 全市场 A股股票型 ETF 扩采集 + OHLC + H3/L2)。

阶段1(commit b8fbed75): 12 汪汪队 ETF评分清单(买8+卖12)。
阶段2(本版,~285 行后端):
  - 扩到全市场 A股股票型 ETF(动态读 akshare fund_etf_fund_daily_em 过滤 类型='指数型-股票')
  - etf_daily 表加 open/high/low 列,fetcher C 返回的 OHLC 全量入库(原只存 close/amount)
  - compute_target_dims H3/L2 ETF 专属:对 ETF close 现算 RSI 上穿30(C1)+BB 下轨回归(B1 辅买)
    +20日高回落5%(D1 卖点)事件化后滚动10日计数填 H3/L2(原 ETF H3/L2=NA 因无 signal_daily)
  - buy_list/sell_list 容量从 12 扩到 top N(可配置,默认 0=全量导出,前端分页处理)
  - 每只 ETF 导出近 OHLC_EXPORT_DAYS(30)日 K线 [date,o,h,l,c] 供前端 sparkline 渲染

复用 compute_alert_for_target(target_type="etf") (app/alert_score.py L527 已支持 ETF)
+ build_reason (app/alert_reason.py L363) 取 human_text 摘要。

输出: static-site/data/ 下 3 个 JSON(2026-11-30 起不再生成 .json.gz: 前端 tryGz=false, 死产物),
      2026-08-05 P0-2 拆分(原单文件 18MB 懒加载):
  - etf_score_list_buy.json  (~1.4MB, br~80KB): meta + counts + buy_list
  - etf_score_list_sell.json (~1.2MB, br~73KB): meta + counts + sell_list
  - etf_score_list_hold.json (~13MB,  br~783KB): meta + counts + hold_list
  前端 app.js renderEtfScore 初始只加载 buy+sell (~153KB br), hold 点"持有观察"才懒加载。
  每 JSON 含完整 meta(date/updated_at/source/universe_count/buy_count/sell_count/hold_count等),
  前端从 buy JSON 取 meta+counts 即可显示 chips("持有 X 只")无需加载 hold。

  etf_score_list_buy.json:
  {
    "date": "20260722",
    "updated_at": "...",
    "source": "全市场 A股股票型 ETF (XXXX 只) - 阶段2 扩采集+OHLC",
    "universe_count": XXXX,
    "buy_count": N, "sell_count": N, "hold_count": N,  # 三分类计数(前端 chip 显示)
    "ohlc_days": 30,
    "buy_list": [
      {etf_code, name, score, hands, amt_pct, high_alert, low_alert, is_national_team, volatility, reason_summary, ohlc,
       dims, adapt, dim_hits, data_thresholds, history_analogy, confidence, sell_action},
      ... (0=全量, 按 low_alert DESC; --buy-top N 取 top N)
    ]
  }
  etf_score_list_sell.json: 同 meta + sell_list(过热 high>=60, 按 high_alert DESC)
  etf_score_list_hold.json: 同 meta + hold_list(持有观察, 按 low_alert DESC)

ohlc 字段格式: [[date, open, high, low, close], ...] 升序(旧->新), 近30交易日。
  数据不足(新ETF/采失败)为空列表 [], 前端 sparkline 不渲染。

排序与过滤口径(2026-07-25 C2 三分类, 回测 a33c9 定):
- buy_list: C2 阈值 high_alert<60 AND hands>=2 AND amt_pct>60(~194只, 原 hands>0 的1064只收紧)
  按 low_alert DESC 排序; score=low_alert(机会分); amt_pct=近60日成交额分位(_compute_hands_multi_dim L787)
- sell_list: 过热 high_alert>=60(~96只, 真正卖出信号), 按 high_alert DESC 排序
  sell_signal: >70 减仓信号(过热) / 60-70 观察(过热风险); score=high_alert(过热分)
- hold_list: 不够格 buy(C2)但不过热 high_alert<60 AND not C2(~919只, 持有观察)
  按 low_alert DESC 排序; score=low_alert; hold_reason="持有观察(未达买入阈值)"
- 数据不足(high_alert=None, ~167只)不进任何 list
- 三分类互斥(每只ETF只进一个list), 数量闭环 buy+sell+hold+数据不足=universe
- reason_summary: build_reason human_text.low (buy/hold) / human_text.high (sell) 前 100 字摘要
- is_national_team: 从 ETF_LIST 12 汪汪队宽基清单判断(app.collector.etf_national_team.is_national_team)

动态采集(自包含,不依赖外部 backfill):
- 首次跑全市场:对每只 ETF 先 fetch_etf_ohlc + upsert(近252日 OHLC,sina 0.3s/只),
  再 compute_alert_for_target。~1371只 ETF 全量约 20 分钟(7分钟采集+12分钟算分)。
- 后续跑增量:DB 已有近5日数据的 ETF 跳过采集,直接 compute_alert(0.5s/只),约 12 分钟。
  (注: universe 数量由 akshare fund_etf_fund_daily_em 过滤 类型=='指数型-股票' 动态返回,
   随市场变动,2026-07-20 实测 1371 只 sh=736 sz=635)

异常处理: 单只 ETF 失败进 errors[], 不中断主流程。

用法:
  .venv/bin/python scripts/export_etf_score_list.py --full-market    # 全市场~1371只, 全量导出(默认 buy_top=sell_top=0)
  .venv/bin/python scripts/export_etf_score_list.py --no-fetch       # 跳过采集,仅算分(快速验证)
  .venv/bin/python scripts/export_etf_score_list.py --buy-top 20 --sell-top 30  # 限 top N(兼容旧默认)
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import sys
import time
import traceback
from pathlib import Path

# 不用 .resolve(): trade-data/scripts 是 trade/scripts 的 hardlink (同 inode),
# resolve() 会跳回 trade 致输出路径绕回 trade
sys.path.insert(0, str(Path(__file__).absolute().parent))
from pick_repo import data_root  # noqa: E402  (#384 批5: 数据根唯一权威入口)
ROOT = data_root()  # #384 批5: 布局派生数据根(不穿透 symlink)
sys.path.insert(0, str(ROOT))

from app.alert_reason import build_reason  # noqa: E402
from app.alert_score import compute_alert_for_target, ETF_ADJUST_ENABLED  # noqa: E402
from app.collector.etf_national_team import (  # noqa: E402
    DB_PATH, ETF_LIST, fetch_etf_ohlc, get_conn, init_db, is_national_team,
    universe_etf_codes, _upsert_daily, _get_worker_tdx,
    _resolve_etf_name_authoritative,
)

DATA_DIR = ROOT / "static-site" / "data"

# 默认 top N(阶段2 扩容:0=全量导出,前端分页处理;可 --buy-top/--sell-top 自定义)
# 阶段1: 8/12; 阶段2 初: 20/30; 阶段2 OHLC: 0/0(全量,配合前端 50/页分页+搜索)
DEFAULT_BUY_TOP = 0
DEFAULT_SELL_TOP = 0
# 动态采集拉近252日(1年,够 RSI14 + MA60 + 252日分位)
FETCH_DAYS = 252
# OHLC K线导出近 N 个交易日(前端 sparkline 用,30日≈6周,够看短期趋势+不过大 JSON)
OHLC_EXPORT_DAYS = 30

# 代表性 ETF 清单(62 只):核心宽基12 + 行业ETF~30 + 主题ETF~20
# 阶段2 不跑全市场 ~1371 只(慢+大部分信号质量低),用代表性清单覆盖主要赛道
# (全市场数量由 akshare 动态返回,加 --full-market 跑全市场)
# name 字段为占位,fetch_etf_ohlc 采集时会用 akshare 返回的基金简称覆盖
REPRESENTATIVE_ETF_CODES: list[tuple[str, str, str]] = [
    # ── 核心宽基 12(ETF_LIST 汪汪队)──
    ("510050", "50ETF华夏", "sh"),
    ("510300", "300ETF华泰柏瑞", "sh"),
    ("510310", "300ETF易方达", "sh"),
    ("159919", "300ETF嘉实", "sz"),
    ("510500", "500ETF南方", "sh"),
    ("159922", "500ETF嘉实", "sz"),
    ("512100", "1000ETF南方", "sh"),
    ("159845", "1000ETF华夏", "sz"),
    ("159915", "创业板ETF易方达", "sz"),
    ("159952", "创业板ETF广发", "sz"),
    ("588000", "科创50ETF华夏", "sh"),
    ("588050", "科创50ETF工银", "sh"),
    # ── 行业 ETF ~30(金融/医药/半导体/新能源/军工/消费/周期)──
    ("512000", "券商ETF", "sh"),
    ("512800", "银行ETF", "sh"),
    ("512070", "非银ETF", "sh"),
    ("512010", "医药ETF", "sh"),
    ("512170", "医疗ETF", "sh"),
    ("159929", "医药ETF汇添富", "sz"),
    ("512480", "半导体ETF", "sh"),
    ("159995", "芯片ETF", "sz"),
    ("515030", "新能源车ETF", "sh"),
    ("515790", "光伏ETF", "sh"),
    ("512660", "军工ETF", "sh"),
    ("512680", "国防ETF", "sh"),
    ("159928", "消费ETF", "sz"),
    ("510150", "消费ETF汇添富", "sh"),
    ("515170", "食品饮料ETF", "sh"),
    ("512690", "酒ETF", "sh"),
    ("515220", "煤炭ETF", "sh"),
    ("512400", "有色金属ETF", "sh"),
    ("512200", "房地产ETF", "sh"),
    ("159611", "电力ETF", "sz"),
    ("515210", "钢铁ETF", "sh"),
    ("159825", "农业ETF", "sz"),
    ("159996", "家电ETF", "sz"),
    ("562990", "物流ETF", "sh"),
    ("159766", "旅游ETF", "sz"),
    ("515880", "通信ETF", "sh"),
    ("159870", "化工ETF", "sz"),
    ("516950", "基建50ETF", "sh"),
    ("512980", "传媒ETF", "sh"),
    ("512720", "计算机ETF", "sh"),
    ("159698", "建材ETF", "sz"),
    # ── 主题 ETF ~20(AI/创新药/碳中和/央企/红利/黄金/机器人)──
    ("159819", "人工智能ETF", "sz"),
    ("515980", "人工智能ETF国联", "sh"),
    ("516510", "云计算ETF", "sh"),
    ("515400", "大数据ETF", "sh"),
    ("159891", "物联网ETF", "sz"),
    ("515050", "5G通信ETF", "sh"),
    ("515120", "创新药ETF", "sh"),
    ("159992", "创新药ETF华宝", "sz"),
    ("159775", "碳中和ETF", "sz"),
    ("159755", "电池ETF", "sz"),
    ("159682", "创业板50ETF", "sz"),
    ("159783", "科创创业50ETF", "sz"),
    ("159920", "北证50ETF", "sz"),
    ("159790", "央企ETF", "sz"),
    ("510880", "红利ETF", "sh"),
    ("515080", "中证红利ETF", "sh"),
    ("512890", "红利低波ETF", "sh"),
    ("518880", "黄金ETF华安", "sh"),
    ("562500", "机器人ETF", "sh"),
]


def _write_json(out_path: Path, payload: dict) -> None:
    """写 JSON(不再生成 .json.gz, 2026-11-30 域D P3-3 死产物清理)。

    前端 fetchJSON 自 2026-08-01 起 tryGz=false, 统一走 .json + CF br 压缩;
    .gz 无人读取只白占磁盘/部署体积。停生成侧(§23.2 根因), 不只是删存量。
    """
    # perf批一 P3-A(2026-08-24): 去 indent=2 改 compact separators, hold/buy/sell 三分件同源同参一处生效;
    # indent 纯缩进空白占 ~49% 体积(16.4MB->7.9MB), 前端 JSON.parse 不受影响(结构零变化)。
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    out_path.write_text(text, encoding="utf-8")


def _summarize(text: str | None, max_len: int = 100) -> str:
    """human_text 前 N 字摘要, 末尾加省略号。"""
    if not text:
        return ""
    text = text.strip()
    if len(text) <= max_len:
        return text
    return text[:max_len] + "..."


def _sell_signal_for_high(high_alert: float | None) -> str:
    """high_alert -> 减仓信号: >70 减仓 / >60 观察 / 否则持有"""
    if high_alert is None:
        return "数据不足"
    if high_alert > 70:
        return "减仓信号(过热)"
    if high_alert > 60:
        return "观察(过热风险)"
    return "持有(未过热)"


# 任务3: 卖出明确化 - 减仓比例% (2026-08-02)
# high_alert -> {pct, label}: 清仓/减仓3/4/1/2/1/4/持有观察/数据不足
# pct=减仓比例(0-100), label=中文动作。前端 sell 行显示 label 替代旧 sell_signal 文案,
# 弹窗用 pct 画进度条明确"减多少"。阈值 85清仓/75减3/4/70减1/2/60减1/4/<60持有观察
def _sell_action_for_high(high_alert: float | None) -> dict:
    """high_alert -> 减仓动作 {pct, label}。pct=建议减仓比例%, label=动作文案。"""
    if high_alert is None:
        return {"pct": 0, "label": "数据不足"}
    if high_alert >= 85:
        return {"pct": 100, "label": "清仓（建议全卖）"}
    if high_alert >= 75:
        return {"pct": 75, "label": "减仓3/4"}
    if high_alert >= 70:
        return {"pct": 50, "label": "减仓1/2"}
    if high_alert >= 60:
        return {"pct": 25, "label": "减仓1/4"}
    return {"pct": 0, "label": "持有观察"}


# 任务2: 置信度算法 - 数据完整度(60%) + 信号一致性(40%) (2026-08-02)
# data_completeness = (avail_h + avail_l) / 16 * 100  (16=8高位+8低位维度)
# signal_consistency = 命中维度数(dims值>=60) / 16 * 100
# confidence_score = completeness*0.6 + consistency*0.4  (0-100)
# level: high>=75 / medium>=50 / low<50
# 对齐 88魔咒 _confZh(L9781) 高/中/低三档显示
def _compute_confidence(dims: dict, adapt: dict) -> dict:
    """dims/adapt -> confidence {score, level, avail_h, avail_l, missing}。"""
    adapt = adapt or {}
    avail_h = int(adapt.get("available_high", 0) or 0)
    avail_l = int(adapt.get("available_low", 0) or 0)
    missing = adapt.get("missing", []) or []
    data_completeness = (avail_h + avail_l) / 16 * 100
    # 命中维度数: dims 值非 None 且 >=60 (HIT_THRESHOLD)
    hit_count = 0
    for v in (dims or {}).values():
        try:
            if v is not None and float(v) >= 60:
                hit_count += 1
        except (TypeError, ValueError):
            continue
    signal_consistency = hit_count / 16 * 100
    score = data_completeness * 0.6 + signal_consistency * 0.4
    level = "high" if score >= 75 else ("medium" if score >= 50 else "low")
    return {
        "score": round(score, 1),
        "level": level,
        "avail_h": avail_h,
        "avail_l": avail_l,
        "missing": missing,
        "hit_count": hit_count,
    }


def _fetch_and_upsert_ohlc(code: str, name: str, conn, client=None) -> int:
    """动态采集单只 ETF 近 FETCH_DAYS 日 OHLC 并 upsert 入 etf_daily(含 open/high/low)。
    返回入库行数。失败返 0。自包含:不依赖外部 backfill 命令。
    client: 可选 tdx_client 复用(ProcessPool worker 进程内只创建一次,避免每只
    fallback 时重新 bestip 测速,见 etf_national_team._get_worker_tdx)。
    """
    start_yyyymmdd = (_dt.datetime.now() - _dt.timedelta(days=FETCH_DAYS)).strftime("%Y%m%d")
    try:
        rows = fetch_etf_ohlc(code, start_yyyymmdd=start_yyyymmdd, client=client)
        if not rows:
            return 0
        for r in rows:
            r["etf_name"] = name
        return _upsert_daily(conn, rows, ["etf_name", "open", "high", "low", "close", "amount"])
    except Exception:  # noqa: BLE001
        return 0


def _fetch_recent_ohlc(code: str, conn, days: int = OHLC_EXPORT_DAYS) -> list:
    """从 etf_daily 表查近 N 个交易日前复权 OHLC K线(前端 sparkline 用)。
    返回 [[date, open, high, low, close], ...] 升序(旧->新), 仅含 OHLC 全非空行。
    days 日历日回溯(含周末)约覆盖 days*0.7 交易日; 取 days*2 兜底确保够 N 交易日。
    数据不足(新ETF/采失败)返空列表, 前端 sparkline 不渲染。

    前复权(2026-08-08 复权阶段2): adj_factor(t)=(accum_nav(t)/close(t))/(accum_nav(latest)/close(latest)),
    使历史价格连续无除权跳变。accum_nav 缺失行/最新行无accum_nav时降级用未复权close。
    """
    cutoff = (_dt.datetime.now() - _dt.timedelta(days=days * 2)).strftime("%Y%m%d")
    try:
        rows = conn.execute(
            "SELECT date, open, high, low, close, accum_nav FROM etf_daily "
            "WHERE etf_code=? AND date>=? "
            "AND open IS NOT NULL AND high IS NOT NULL "
            "AND low IS NOT NULL AND close IS NOT NULL "
            "ORDER BY date DESC LIMIT ?",
            (code, cutoff, days),
        ).fetchall()
        if not rows:
            return []
        # DESC 查出 -> 反转成升序(旧->新, 前端 sparkline 左->右)
        rows = list(reversed(rows))
        # 前复权: 以最新行为基准
        latest = rows[-1]
        latest_nav = latest["accum_nav"]
        latest_close = latest["close"]
        result = []
        if latest_nav is not None and latest_close and latest_close > 0:
            base_ratio = latest_nav / latest_close
            for r in rows:
                nav = r["accum_nav"]
                cl = r["close"]
                if nav is not None and cl and cl > 0:
                    adj = (nav / cl) / base_ratio
                else:
                    adj = 1.0
                result.append([r["date"], r["open"] * adj, r["high"] * adj, r["low"] * adj, cl * adj])
        else:
            # accum_nav 缺失(QDII跨境ETF等),降级用未复权 close
            for r in rows:
                result.append([r["date"], r["open"], r["high"], r["low"], r["close"]])
        return result
    except Exception:  # noqa: BLE001
        return []


def _has_recent_data(conn, code: str, days: int = 5) -> bool:
    """检查 etf_daily 近 days 日 OHLC 是否完整(open/high/low/close 都非 NULL)。
    只查 close 会漏 OHLC 缺失(9只汪汪队宽基历史 pipeline_daily 只拉近15日 OHLC 未回填),
    改查 OHLC 四列全非空,不齐则上层会触发 fetch_etf_ohlc 补采。
    """
    cutoff = (_dt.datetime.now() - _dt.timedelta(days=days * 2)).strftime("%Y%m%d")
    r = conn.execute(
        "SELECT COUNT(*) FROM etf_daily WHERE etf_code=? AND date>=? "
        "AND close IS NOT NULL AND open IS NOT NULL "
        "AND high IS NOT NULL AND low IS NOT NULL",
        (code, cutoff),
    ).fetchone()
    return r[0] > 0


def _compute_volatility(code: str, conn, lookback_days: int = 30, skip_refetch: bool = False) -> float | None:
    """计算 ETF 近期波动率(方案3 手数调整输入)。

    查 etf_daily 近 lookback_days 日前复权 OHLC,若完整行 < 20 则调
    fetch_etf_ohlc(code, start=FETCH_DAYS日前) + _upsert_daily 补采(单只~0.3s),
    再用 _atr(period=20, Wilder smoothing).iloc[-1] / close.iloc[-1] * 100 得波动率%。

    skip_refetch=True(ab-#37 C3 空返降重试):worker 采集阶段已返 0 行(空返/QDII/停牌)
    后不再进 mootdx 二次拉取——空返标的本轮已拉过 1 次,补采大概率仍空,省重复 mootdx
    paged 拉取。仅当 _fetch_and_upsert_ohlc 返回 0 时传 True,正常数据不跳过补采(保
    9 只汪汪队宽基历史 OHLC 缺失时仍能补)。

    前复权(2026-08-08 复权阶段2): adj_factor(t)=(accum_nav(t)/close(t))/(accum_nav(latest)/close(latest)),
    使 ATR 不受除权日跳变污染。accum_nav 缺失时降级用未复权 close。

    返回 volatility%(float),数据不足/NaN/异常兜底返 None(上层降级用 base 老逻辑)。
    """
    import pandas as pd
    from app.compute.signals import _atr

    cutoff = (_dt.datetime.now() - _dt.timedelta(days=lookback_days * 2)).strftime("%Y%m%d")
    rows = conn.execute(
        "SELECT date, open, high, low, close, accum_nav FROM etf_daily "
        "WHERE etf_code=? AND date>=? "
        "AND open IS NOT NULL AND high IS NOT NULL "
        "AND low IS NOT NULL AND close IS NOT NULL "
        "ORDER BY date",
        (code, cutoff),
    ).fetchall()

    # OHLC 完整行不足 20 -> 补采(9只汪汪队宽基历史 OHLC 缺失走此分支)
    # ab-#37 C3:skip_refetch=True 时跳过补采(空返 ETF 本轮已拉 1 次,不重复 mootdx 二次拉取)
    if not skip_refetch and len(rows) < 20:
        start_yyyymmdd = (_dt.datetime.now() - _dt.timedelta(days=FETCH_DAYS)).strftime("%Y%m%d")
        try:
            new_rows = fetch_etf_ohlc(code, start_yyyymmdd=start_yyyymmdd)
            if new_rows:
                # etf_name 交给 _upsert_daily 前置规范化契约(2026-11-07 闭合):
                #   优先用 DB 已有非占位名 > board_etf_map 权威名; 都无时 _upsert_daily
                #   用 code 占位哨兵(非 NULL, loader 排除占位行)。这里只设能解析到的真实名,
                #   None/空留给 _upsert_daily 前置规范化处理(不再从 fields 移除 etf_name, 防新行 NULL)。
                name_row = conn.execute(
                    "SELECT etf_name FROM etf_daily WHERE etf_code=? "
                    "AND etf_name IS NOT NULL AND etf_name <> '' "
                    "AND etf_name <> etf_code LIMIT 1",
                    (code,),
                ).fetchone()
                etf_name = name_row[0] if name_row else _resolve_etf_name_authoritative(code)
                for r in new_rows:
                    r["etf_name"] = etf_name  # 真实名 or None(_upsert_daily 前置规范化兜底)
                _upsert_daily(conn, new_rows,
                              ["etf_name", "open", "high", "low", "close", "amount"])
                conn.commit()
                # 重查补采后的数据
                rows = conn.execute(
                    "SELECT date, open, high, low, close, accum_nav FROM etf_daily "
                    "WHERE etf_code=? AND date>=? "
                    "AND open IS NOT NULL AND high IS NOT NULL "
                    "AND low IS NOT NULL AND close IS NOT NULL "
                    "ORDER BY date",
                    (code, cutoff),
                ).fetchall()
        except Exception:  # noqa: BLE001
            return None

    if len(rows) < 20:
        return None  # 补采后仍不足,数据不足降级

    # 前复权: 以最新行为基准
    latest = rows[-1]
    latest_nav = latest["accum_nav"]
    latest_close = latest["close"]
    if latest_nav is not None and latest_close and latest_close > 0:
        base_ratio = latest_nav / latest_close
        high_vals = []
        low_vals = []
        close_vals = []
        for r in rows:
            nav = r["accum_nav"]
            cl = r["close"]
            if nav is not None and cl and cl > 0:
                adj = (nav / cl) / base_ratio
            else:
                adj = 1.0
            high_vals.append(r["high"] * adj)
            low_vals.append(r["low"] * adj)
            close_vals.append(cl * adj)
        high = pd.Series(high_vals, dtype=float)
        low = pd.Series(low_vals, dtype=float)
        close = pd.Series(close_vals, dtype=float)
    else:
        # accum_nav 缺失,降级用未复权
        high = pd.Series([r["high"] for r in rows], dtype=float)
        low = pd.Series([r["low"] for r in rows], dtype=float)
        close = pd.Series([r["close"] for r in rows], dtype=float)

    try:
        atr_series = _atr(high, low, close, period=20)
        atr_last = atr_series.iloc[-1]
        close_last = close.iloc[-1]
        if pd.isna(atr_last) or pd.isna(close_last) or close_last == 0:
            return None
        return float(atr_last / close_last * 100)
    except Exception:  # noqa: BLE001
        return None


def _process_one_etf_worker(args):
    """ProcessPool worker: 处理单只 ETF (fetch+compute+build_reason+volatility)。

    进程隔离 V8 isolate(akshare fund_etf_hist_sina 内部 py_mini_racer.MiniRacer()
    V8 isolate 非线程安全,B4 教训:ThreadPool 并发会崩 V8,必须 ProcessPool)。
    每个子进程独立 get_conn()(WAL + busy_timeout=30000 兜底并发写)。

    args = (code, name, mkt, no_fetch)
    返回 dict(主进程组装 buy_list/sell_list/errors,不再访问 alert/pos)。
    """
    code, name, _mkt, no_fetch = args
    import traceback as _tb

    res = {
        "code": code, "name": name, "error": None, "traceback": "",
        "high_alert": None, "low_alert": None, "date": "",
        "is_nt": False, "vol": None, "alert_hands": 0, "pos_volatility": None,
        "in_buy": False, "in_sell": False, "in_hold": False, "amt_pct": None,
        "low_text": "", "high_text": "",
        "fetch_count": 0, "skip_count": 0,
        "ohlc": [],  # 近 OHLC_EXPORT_DAYS 日 K线 [[date,o,h,l,c],...] 升序
        # 任务2/3(2026-08-02): 决策依据明细 + 置信度 + 卖出动作(供前端弹窗5区块)
        "dims": {}, "adapt": {}, "dim_hits": {}, "data_thresholds": {},
        "history_analogy": None, "confidence": None, "sell_action": None,
    }
    try:
        init_db()  # 幂等:子进程首次跑加 open/high/low 列
        conn = get_conn()
        try:
            # 动态采集(自包含):DB 无近5日数据 -> fetch+upsert
            # ab-#37 C2:复用 _get_worker_tdx()(ProcessPool 进程内只创建一次 tdx_client,
            # 避免每只 ETF fallback 时重新 bestip 测速);C3:采集返 0 行(空返)时后续
            # _compute_volatility 传 skip_refetch=True 不再进 mootdx 二次拉取。
            fetch_ok = False
            executed_fetch = False
            if not no_fetch:
                if _has_recent_data(conn, code):
                    res["skip_count"] = 1
                else:
                    executed_fetch = True
                    n = _fetch_and_upsert_ohlc(code, name, conn, client=_get_worker_tdx())
                    if n > 0:
                        res["fetch_count"] = 1
                        fetch_ok = True

            alert = compute_alert_for_target(code, "etf")
            high_alert = alert.get("high")
            low_alert = alert.get("low")
            date = alert.get("date") or ""
            res["high_alert"] = high_alert
            res["low_alert"] = low_alert
            res["date"] = date
            res["is_nt"] = is_national_team(code)

            # _compute_volatility 保留: 触发 OHLC 补采 + 输出 volatility 字段
            # ab-#37 C3:仅"执行了 fetch 且返 0 行"(空返/QDII/停牌)时 skip_refetch=True 不再
            # mootdx 二次拉取;skip 分支(近5日有数据)与 --no-fetch 分支保持 False 维持补采能力
            # (近5日有数据但近30日完整行<20 的宽基 ETF 仍会补采历史,见 L497 注释场景)。
            skip_refetch = (executed_fetch and n == 0)
            vol = _compute_volatility(code, conn, skip_refetch=skip_refetch)
            res["vol"] = vol

            # 导出近 N 日 OHLC K线(前端 sparkline 用, 数据不足返空列表)
            res["ohlc"] = _fetch_recent_ohlc(code, conn, days=OHLC_EXPORT_DAYS)

            pos = alert.get("position") or {}
            res["alert_hands"] = pos.get("hands", 0)
            res["pos_volatility"] = pos.get("volatility")

            # C2 买入阈值(2026-07-25 回测 a33c9 定): hands>=2 AND amt_pct>60
            # 从原 hands>0(1064只)收紧到 ~194只, regime-agnostic, 误杀合理
            # amt_pct 从 position.detail.amt_pct 取(_compute_hands_multi_dim L787 算出)
            pos_detail = pos.get("detail") or {}
            amt_pct = pos_detail.get("amt_pct")
            res["amt_pct"] = amt_pct
            has_alert = high_alert is not None
            in_buy = (has_alert and high_alert < 60
                      and res["alert_hands"] >= 2
                      and amt_pct is not None and amt_pct > 60)
            # 三分类(2026-07-25): buy=C2 / sell=过热(high>=60) / hold=不够格buy但不过热
            # 数据不足(high_alert=None)不进任何 list; 数量闭环 buy+sell+hold+数据不足=universe
            in_sell = has_alert and high_alert >= 60
            in_hold = has_alert and high_alert < 60 and not in_buy
            res["in_buy"] = in_buy
            res["in_sell"] = in_sell
            res["in_hold"] = in_hold

            if in_buy or in_sell or in_hold:
                reason = build_reason(code, "etf", alert_result=alert, include_analogy=True)
                human = reason.get("human_text", {})
                res["low_text"] = _summarize(human.get("low"))
                res["high_text"] = _summarize(human.get("high"))
                # 任务2/3(2026-08-02): 取结构化明细供前端弹窗
                # alert 已有 dims/adapt, build_reason 已返回 dim_hits/data_thresholds/history_analogy,
                # 此前未取致前端只能显示 reason_summary 摘要, 现补全供 openEtfScoreDetailModal 5区块渲染
                res["dims"] = alert.get("dims", {}) or {}
                res["adapt"] = alert.get("adapt", {}) or {}
                res["dim_hits"] = reason.get("dim_hits", {}) or {}
                res["data_thresholds"] = reason.get("data_thresholds", {}) or {}
                res["history_analogy"] = reason.get("history_analogy")
                res["confidence"] = _compute_confidence(res["dims"], res["adapt"])
                res["sell_action"] = _sell_action_for_high(high_alert)
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        res["error"] = f"{type(e).__name__}: {e}"
        res["traceback"] = _tb.format_exc(limit=3)
    return res


def main() -> None:
    parser = argparse.ArgumentParser(description="P1-新-C 阶段2 全市场 ETF评分清单")
    parser.add_argument("--no-fetch", action="store_true",
                        help="跳过动态采集,仅用 DB 已有数据算分(快速验证)")
    parser.add_argument("--buy-top", type=int, default=DEFAULT_BUY_TOP,
                        help=f"buy_list 容量(默认 {DEFAULT_BUY_TOP}=全量导出,>0 取 top N)")
    parser.add_argument("--sell-top", type=int, default=DEFAULT_SELL_TOP,
                        help=f"sell_list 容量(默认 {DEFAULT_SELL_TOP}=全量导出,>0 取 top N)")
    parser.add_argument("--limit", type=int, default=0,
                        help="只跑前 N 只 ETF(0=全部,用于小规模验证)")
    parser.add_argument("--full-market", action="store_true",
                        help="跑全市场 A股股票型 ETF(universe_etf_codes,~1300-1400 只,慢)"
                             " 默认跑代表性 62 只清单(核心宽基12+行业~30+主题~20)")
    args = parser.parse_args()

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    init_db()  # 幂等:首次跑加 open/high/low 列
    if args.full_market:
        universe = universe_etf_codes(refresh=True)
    else:
        universe = list(REPRESENTATIVE_ETF_CODES)
        print(f"  [universe] 用代表性清单 {len(universe)} 只 "
              f"(核心宽基12+行业~30+主题~20,加 --full-market 跑全市场)", flush=True)
    if args.limit > 0:
        universe = universe[:args.limit]
    print(f"-> 预生成 {len(universe)} 只全市场 ETF评分清单 (etf_score_list.json) ...")
    print(f"   buy_top={args.buy_top} sell_top={args.sell_top} fetch={'skip' if args.no_fetch else 'on'}")
    t_start = time.time()
    buy_list: list[dict] = []
    sell_list: list[dict] = []
    hold_list: list[dict] = []
    errors: list[dict] = []
    payload_date = ""
    fetch_count = 0
    skip_count = 0

    # ProcessPool 并行处理(akshare fund_etf_hist_sina 内部 py_mini_racer V8 isolate
    # 非线程安全,B4 教训:ThreadPool 并发会崩 V8,必须 ProcessPool 进程隔离)。
    # 每个子进程独立 get_conn()(WAL + busy_timeout=30000 兜底并发写串行化)。
    # 小批量(<=20)走串行避免 ProcessPool 启动开销(验证/调试用)。
    from concurrent.futures import ProcessPoolExecutor, as_completed
    from concurrent.futures.process import BrokenProcessPool

    _worker_args = [(code, name, _mkt, args.no_fetch) for code, name, _mkt in universe]
    results: list[dict] = []
    use_parallel = args.full_market or len(universe) > 20
    if use_parallel and _worker_args:
        n_workers = min(8, len(_worker_args))
        print(f"  [parallel] ProcessPool {n_workers} workers, {len(universe)} ETFs", flush=True)
        _t_par = time.time()
        try:
            with ProcessPoolExecutor(max_workers=n_workers) as ex:
                futures = {ex.submit(_process_one_etf_worker, a): a[0] for a in _worker_args}
                done = 0
                for fut in as_completed(futures):
                    try:
                        results.append(fut.result())
                    except Exception as e:  # noqa: BLE001  单只失败不中断
                        code = futures[fut]
                        results.append({
                            "code": code, "name": "", "error": f"{type(e).__name__}: {e}",
                            "traceback": "", "high_alert": None, "low_alert": None,
                            "date": "", "is_nt": False, "vol": None, "alert_hands": 0,
                            "pos_volatility": None, "in_buy": False, "in_sell": False,
                            "in_hold": False, "amt_pct": None,
                            "low_text": "", "high_text": "",
                            "fetch_count": 0, "skip_count": 0,
                            # 任务2/3: 兜底 stub 补齐新字段(None/空), 防组装时 KeyError
                            "dims": {}, "adapt": {}, "dim_hits": {},
                            "data_thresholds": {}, "history_analogy": None,
                            "confidence": None, "sell_action": None,
                        })
                    done += 1
                    if done % 100 == 0:
                        print(f"  [parallel] {done}/{len(universe)} done", flush=True)
        except (BrokenProcessPool, Exception) as e:  # noqa: BLE001
            print(f"  [parallel] WARNING ProcessPool 异常({type(e).__name__}: {e}), "
                  f"fallback 串行", flush=True)
            results = [_process_one_etf_worker(a) for a in _worker_args]
        print(f"  [parallel] 完成 {time.time()-_t_par:.1f}s ({len(results)} results)", flush=True)
    else:
        # 小批量(<=20):串行(验证用,避免 ProcessPool 启动开销)
        results = [_process_one_etf_worker(a) for a in _worker_args]

    # 组装结果(主进程,不再访问 conn/alert)
    for i, res in enumerate(results, 1):
        code = res["code"]
        name = res["name"]
        if res["error"]:
            errors.append({
                "etf_code": code, "name": name,
                "error": res["error"], "traceback": res["traceback"],
            })
            if len(errors) <= 5:
                print(f"  [{i:4d}/{len(universe)}] {code} {name} FAILED: "
                      f"{res['error']}", flush=True)
            continue

        fetch_count += res["fetch_count"]
        skip_count += res["skip_count"]

        date = res["date"]
        if date and not payload_date:
            payload_date = date

        high_alert = res["high_alert"]
        low_alert = res["low_alert"]
        is_nt = res["is_nt"]
        vol = res["vol"]
        alert_hands = res["alert_hands"]

        if i <= 5 or res["in_buy"]:
            print(f"  [{i:4d}/{len(universe)}] {code} {name[:10]}: "
                  f"high={high_alert} low={low_alert}"
                  f"{' [BUY]' if res['in_buy'] else ''}", flush=True)

        if res["in_buy"]:
            # vol 优先用 alert.position.volatility(新公式算的),兜底用 _compute_volatility
            pos_vol = res["pos_volatility"]
            out_vol = pos_vol if pos_vol is not None else (round(vol, 2) if vol is not None else None)
            buy_list.append({
                "etf_code": code,
                "name": name,
                "score": low_alert,
                "hands": alert_hands,
                "amt_pct": res["amt_pct"],  # C2 流动性分位(近60日成交额分位)
                "high_alert": high_alert,
                "low_alert": low_alert,
                "is_national_team": is_nt,
                "volatility": out_vol,
                "reason_summary": res["low_text"],
                "ohlc": res["ohlc"],
                # 任务2/3: 决策依据明细(弹窗5区块用) + 置信度 + 卖出动作
                "dims": res["dims"],
                "adapt": res["adapt"],
                "dim_hits": res["dim_hits"],
                "data_thresholds": res["data_thresholds"],
                "history_analogy": res["history_analogy"],
                "confidence": res["confidence"],
                "sell_action": res["sell_action"],
            })

        if res["in_sell"]:
            sell_list.append({
                "etf_code": code,
                "name": name,
                "score": high_alert,
                "high_alert": high_alert,
                "low_alert": low_alert,
                "sell_signal": _sell_signal_for_high(high_alert),
                "is_national_team": is_nt,
                "reason_summary": res["high_text"],
                "ohlc": res["ohlc"],
                # 任务2/3: 决策依据明细 + 置信度 + 卖出动作(sell 行显示 sell_action.label 替代旧文案)
                "dims": res["dims"],
                "adapt": res["adapt"],
                "dim_hits": res["dim_hits"],
                "data_thresholds": res["data_thresholds"],
                "history_analogy": res["history_analogy"],
                "confidence": res["confidence"],
                "sell_action": res["sell_action"],
            })

        if res["in_hold"]:
            # hold_list: 不够格 buy(C2)但不过热(high<60), 持有观察
            # score 用 low_alert(机会分, 与 buy 同口径; high<60 机会仍存)
            # 两种语义: ① high 40-60 观察过热风险(原 sell_list 持有档) ② high<60 但 hands<2 或 amt<=60 流动性/手数不足
            hold_list.append({
                "etf_code": code,
                "name": name,
                "score": low_alert,
                "high_alert": high_alert,
                "low_alert": low_alert,
                "hold_reason": "持有观察(未达买入阈值)",
                "is_national_team": is_nt,
                "reason_summary": res["low_text"] or res["high_text"],
                "ohlc": res["ohlc"],
                # 任务2/3: 决策依据明细 + 置信度 + 卖出动作(hold 也有, 保持三分类字段一致便于前端统一渲染)
                "dims": res["dims"],
                "adapt": res["adapt"],
                "dim_hits": res["dim_hits"],
                "data_thresholds": res["data_thresholds"],
                "history_analogy": res["history_analogy"],
                "confidence": res["confidence"],
                "sell_action": res["sell_action"],
            })

    # 排序 + 取 top N (0=全量导出, 前端分页处理)
    buy_list.sort(key=lambda x: (x.get("low_alert") or 0), reverse=True)
    sell_list.sort(key=lambda x: (x.get("high_alert") or 0), reverse=True)
    hold_list.sort(key=lambda x: (x.get("low_alert") or 0), reverse=True)
    if args.buy_top > 0:
        buy_list = buy_list[:args.buy_top]
    if args.sell_top > 0:
        sell_list = sell_list[:args.sell_top]

    # P0-2 (2026-08-05): 拆 3 JSON (buy/sell/hold) + 懒加载, 替换原单文件 etf_score_list.json
    # 每 JSON 含完整 meta + 三分类计数(buy_count/sell_count/hold_count), 前端从 buy JSON 取
    # meta+counts 即可显示 chips("持有 X 只")无需加载 hold JSON(13MB br~783KB 懒加载)
    # errors 进 buy JSON(前端 renderEtfScore 从 buy JSON 读 meta, errors 跟随)
    meta = {
        "date": payload_date,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "source": (f"全市场 A股股票型 ETF ({len(universe)} 只) - 阶段2 扩采集+OHLC"
                   f" [ETF调权={'on' if ETF_ADJUST_ENABLED else 'off(待回测验证)'}]"
                   if args.full_market
                   else f"代表性 ETF 清单 ({len(universe)} 只: 核心宽基12+行业~30+主题~20) - 阶段2+OHLC"
                   f" [ETF调权={'on' if ETF_ADJUST_ENABLED else 'off(待回测验证)'}]"),
        "universe_count": len(universe),
        "full_market": args.full_market,
        "etf_adjust": ETF_ADJUST_ENABLED,  # 阶段2: 是否启用 ETF 专属调权(默认 off,待回测验证)
        "buy_top": args.buy_top,
        "sell_top": args.sell_top,
        "ohlc_days": OHLC_EXPORT_DAYS,  # 每只 ETF 导出近 N 日 OHLC K线(前端 sparkline)
        "fetch_count": fetch_count,
        "skip_count": skip_count,
        "buy_count": len(buy_list),
        "sell_count": len(sell_list),
        "hold_count": len(hold_list),
    }

    # 3 个拆分 JSON (各自 meta + list), 替换原单文件
    payload_buy = dict(meta)
    payload_buy["buy_list"] = buy_list
    if errors:
        payload_buy["errors"] = errors
    out_buy = DATA_DIR / "etf_score_list_buy.json"
    _write_json(out_buy, payload_buy)

    payload_sell = dict(meta)
    payload_sell["sell_list"] = sell_list
    out_sell = DATA_DIR / "etf_score_list_sell.json"
    _write_json(out_sell, payload_sell)

    payload_hold = dict(meta)
    payload_hold["hold_list"] = hold_list
    out_hold = DATA_DIR / "etf_score_list_hold.json"
    _write_json(out_hold, payload_hold)

    elapsed = time.time() - t_start
    print(f"\n✓ 完成: universe={len(universe)} buy={len(buy_list)} sell={len(sell_list)} "
          f"hold={len(hold_list)} err={len(errors)} fetch={fetch_count} skip={skip_count} 耗时={elapsed:.1f}s")
    print(f"  输出: {out_buy} + {out_sell} + {out_hold}")


if __name__ == "__main__":
    main()
