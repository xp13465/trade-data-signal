# -*- coding: utf-8 -*-
"""#407 每日必达清单看门狗 —— pytest 自验(2026-12-20)。

权威口径 = docs/ops/mustreach-watchdog-design-20261220.md(用户拍板: 只认「每个交易日
必须产出的最终产物在不在」, 不看过程退出码)。覆盖设计 §7 测试要求 E1-E8:

  E1  A1 主速递缺失检测(合成台账, 断档当日即红)
  E2  台账不可判定 → 独立 warn 键 mustreach:ledger_unreadable(L60 家族, 不判全表缺失);
      三形态: 文件缺失 / 全垃圾行 / 窗口(21 天)内零行
  E3  deadline 在飞零误报: 截止时刻未过 → 断言 T-1; 已过 → 断言当日
  E4  云上真实台账回放(fixture 2026-11-25~12-18): 断言「主速递连续 14 个交易日缺失」
      (12-01~12-18 断档段) + A2/A3/A4/A5 零误报; 同时断言 22:35 真实巡检时点(A1 截止
      23:26 未过)计 13 个交易日 —— 在飞口径下不虚报 14
  E5  源码形状守卫: run() 注册三行 + 三函数定义在源文(删注册行必红, L52 家族)
  E6  A5 条件必达: signal_daily 当日有信号行且台账无 A5 → warn; 无信号行 → 不告警
  E7  C 族 DB 判据: MAX(date) 落后最近交易日 ≥2 交易日 → severe; us_futures LIKE 整族;
      gold 周六夜盘超前不惩罚; 非交易日不判; 零行 → 「无任何数据」
  E8  B 族文件判据: B1/B2 落后 ≥1 交易日 → severe; B3 news mtime>6h → warn(工作日);
      B4 lab 当日 19:00 后未更新 → warn; 非交易日不判

零外发铁律(§18 L48 / memory notify-script-selftest-must-stub): 三个被测函数为纯只读
  判定(不发通知), 本文件全用例**无任何发送路径** —— 不 import notify, 不碰 run_alerts。

时敏纪律(L51 / memory tests-freeze-today-must-inject): 被测函数取「today」参数注入,
  全部用例显式传固定 datetime(2026-12-18 …), 不依赖真实 today; 不替换标准库 date 类。

跑法: python3 -m pytest -q scripts/tests/test_mustreach_watchdog_20261220.py
"""
from __future__ import annotations

import ast
import json
import os
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).absolute().parent.parent))
import check_data_gap_alerts as cdg  # noqa: E402

ROOT = Path(__file__).absolute().parent.parent.parent
FIXTURE_LEDGER = Path(__file__).absolute().parent / "fixtures" / "alert_ledger_20261125_20261218.jsonl"

# 断言计数下限(防收集/执行异常致「0 断言假绿」, §18 L49 / 仿 #201/#193)
_MIN_ASSERTIONS = 55
_N = [0]


def _chk(cond, msg=""):
    _N[0] += 1
    assert cond, msg


def _mk_cal_days(d0: str, d1: str) -> list[str]:
    """合成交易日历: 区间内周一~周五(2026-11~12 无 A 股节假日, 与云上真实日历逐日一致)。"""
    a = datetime.strptime(d0, "%Y%m%d")
    b = datetime.strptime(d1, "%Y%m%d")
    out = []
    while a <= b:
        if a.weekday() < 5:
            out.append(a.strftime("%Y%m%d"))
        a += timedelta(days=1)
    return out


def _mk_repo(tmp_path: Path, days: list[str]) -> Path:
    repo = tmp_path / "repo"
    (repo / "data" / "alerts").mkdir(parents=True)
    (repo / "static-site" / "data").mkdir(parents=True)
    (repo / "data" / "trade_dates.txt").write_text("\n".join(days) + "\n", encoding="utf-8")
    return repo


def _put_ledger(repo: Path, rows: list[dict]) -> None:
    with open(repo / "data" / "alerts" / "alert_ledger.jsonl", "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


# ─────────────────────────── E1: 合成台账, A1 断档当日即红 ───────────────────────────
def test_e1_a1_missing_same_day(tmp_path):
    days = _mk_cal_days("20261201", "20261218")
    repo = _mk_repo(tmp_path, days)
    # 12-17 有 A1, 12-18(截止 23:26 已过)没有 → miss=1 ≥ N=1 即红
    _put_ledger(repo, [{"ts": "2026-12-17 18:00:00",
                        "subject": "[情绪速递·T日盘后] 2026-12-17 周三 | 恐贪测试"}])
    fs = cdg.check_mustreach_deliveries(repo, datetime(2026, 12, 18, 23, 30))
    keys = {f.key for f in fs}
    _chk("mustreach:daily_summary_main" in keys, f"A1 缺失未告警: {keys}")
    f1 = next(f for f in fs if f.key == "mustreach:daily_summary_main")
    _chk(f1.level == "severe", f"A1 级别应为 severe: {f1.level}")
    _chk("1 个交易日" in f1.title, f"A1 应计 1 个交易日缺失: {f1.title}")
    # A2-A5 台账无行 → 也会各告一条(它们本就缺); 但 A5 无信号行不告(E6 单测覆盖)。
    # 本用例聚焦 A1: 断言 A1 在, 且 A2 缺失也同步告出(同源兜底)
    _chk("mustreach:daily_summary_supplement" in keys, f"A2 同样缺失应告: {keys}")


def test_e1_all_present_no_alert(tmp_path):
    days = _mk_cal_days("20261201", "20261218")
    repo = _mk_repo(tmp_path, days)
    _put_ledger(repo, [
        {"ts": "2026-12-18 18:00:00", "subject": "[情绪速递·T日盘后] 2026-12-18 周五 | 测试"},
        {"ts": "2026-12-18 20:30:00", "subject": "[补充速递·T日] 2026-12-18 周五 | 测试"},
        {"ts": "2026-12-18 20:50:00", "subject": "📊 每日速递 20261218:⚪ 测试"},
        {"ts": "2026-12-18 20:55:00", "subject": "[每日速递] 20261218 测试"},
        {"ts": "2026-12-18 21:30:00", "subject": "[盘中实时·买卖点信号] 20261218 测试"},
    ])
    fs = cdg.check_mustreach_deliveries(repo, datetime(2026, 12, 18, 23, 30))
    _chk(fs == [], f"五产物全在仍告警: {[(f.key, f.title) for f in fs]}")


def test_e1_non_trading_day_skips(tmp_path):
    days = _mk_cal_days("20261214", "20261218")  # 12-19/20 周末不在历
    repo = _mk_repo(tmp_path, days)
    _put_ledger(repo, [{"ts": "2026-12-17 18:00:00", "subject": "[情绪速递·T日盘后] 2026-12-17 周三"}])
    fs = cdg.check_mustreach_deliveries(repo, datetime(2026, 12, 19, 22, 35))
    _chk(fs == [], f"非交易日不应判定: {fs}")
    fs17 = cdg.check_mustreach_files(repo, datetime(2026, 12, 19, 22, 35))
    _chk(fs17 == [], f"非交易日 B 族不应判定: {fs17}")
    fs18 = cdg.check_mustreach_db(repo, datetime(2026, 12, 19, 22, 35))
    _chk(fs18 == [], f"非交易日 C 族不应判定: {fs18}")


# ──────────────── E2: 台账不可判定 → 独立 warn 键, 不判全表缺失(L60 家族) ────────────────
def test_e2_ledger_unreadable_three_forms(tmp_path):
    days = _mk_cal_days("20261201", "20261218")
    # 形态 1: 文件缺失
    repo = _mk_repo(tmp_path, days)
    fs = cdg.check_mustreach_deliveries(repo, datetime(2026, 12, 18, 23, 30))
    _chk([f.key for f in fs] == [cdg.MUSTREACH_LEDGER_KEY],
         f"台账缺失应只出 ledger_unreadable: {[(f.key, f.level) for f in fs]}")
    _chk(fs[0].level == "warn", f"不可判定应为 warn 不判全表缺失: {fs[0].level}")
    _chk("alert_ledger.jsonl" in fs[0].detail and "ts" in fs[0].detail,
         f"detail 应写明缺失文件与期望格式(L60③): {fs[0].detail[:80]}")
    # 形态 2: 全垃圾行
    p = repo / "data" / "alerts" / "alert_ledger.jsonl"
    p.write_text("not-json\n{{{\n\n", encoding="utf-8")
    fs = cdg.check_mustreach_deliveries(repo, datetime(2026, 12, 18, 23, 30))
    _chk([f.key for f in fs] == [cdg.MUSTREACH_LEDGER_KEY], f"垃圾行应出 ledger_unreadable: {fs}")
    # 形态 3: 窗口内零行(只有 >21 天前的旧行)
    old = (datetime(2026, 12, 18) - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    p.write_text(json.dumps({"ts": old, "subject": "[情绪速递·T日盘后] 2026-11-18 周三"}) + "\n",
                 encoding="utf-8")
    fs = cdg.check_mustreach_deliveries(repo, datetime(2026, 12, 18, 23, 30))
    _chk([f.key for f in fs] == [cdg.MUSTREACH_LEDGER_KEY],
         f"窗口内零行应出 ledger_unreadable(不可判定≠全缺): {fs}")


# ──────────────── E3: deadline 在飞零误报(未过截止断言 T-1, 已过断言当日) ────────────────
def test_e3_inflight_zero_false_positive(tmp_path):
    days = _mk_cal_days("20261201", "20261218")
    repo = _mk_repo(tmp_path, days)
    # A1 只在 12-17 有行; 其余产品按各自 D* 铺满(22:35 时点: A2/A4/A5 断言 12-18,
    # A3 断言 12-17) → 唯一变量 = A1 的在飞语义
    _put_ledger(repo, [
        {"ts": "2026-12-17 18:00:00", "subject": "[情绪速递·T日盘后] 2026-12-17 周三 | 测试"},
        {"ts": "2026-12-18 20:30:00", "subject": "[补充速递·T日] 2026-12-18 周五 | 测试"},
        {"ts": "2026-12-17 20:50:00", "subject": "📊 每日速递 20261217:⚪ 测试"},
        {"ts": "2026-12-18 20:55:00", "subject": "[每日速递] 20261218 测试"},
        {"ts": "2026-12-18 21:30:00", "subject": "[盘中实时·买卖点信号] 20261218 测试"},
    ])
    fs = cdg.check_mustreach_deliveries(repo, datetime(2026, 12, 18, 22, 35))
    _chk(fs == [], f"在飞时段(截止未过)断言 T-1 应零误报: {[(f.key, f.title) for f in fs]}")
    # 同一仓库 23:30(截止已过)→ 断言 12-18, 缺 → miss=1 告警
    fs = cdg.check_mustreach_deliveries(repo, datetime(2026, 12, 18, 23, 30))
    _chk(any(f.key == "mustreach:daily_summary_main" and "1 个交易日" in f.title for f in fs),
         f"截止已过应断言当日并告警: {[(f.key, f.title) for f in fs]}")


def test_e3_deadline_boundary_a2(tmp_path):
    days = _mk_cal_days("20261201", "20261218")
    repo = _mk_repo(tmp_path, days)
    # A2 截止 21:05: 21:00 断言 12-17(在档零误报), 21:05 起断言 12-18
    _put_ledger(repo, [{"ts": "2026-12-17 20:30:00",
                        "subject": "[补充速递·T日] 2026-12-17 周三"}])
    fs = cdg.check_mustreach_deliveries(repo, datetime(2026, 12, 18, 21, 0))
    _chk(not any(f.key == "mustreach:daily_summary_supplement" for f in fs),
         f"A2 截止前应零误报: {fs}")
    fs = cdg.check_mustreach_deliveries(repo, datetime(2026, 12, 18, 21, 5))
    _chk(any(f.key == "mustreach:daily_summary_supplement" for f in fs),
         f"A2 截止时点起应断言当日: {fs}")


# ──────────── E4: 云上真实台账回放(11-25~12-18, 主速递断发事故段零遗漏复现) ────────────
def _mk_replay_repo(tmp_path: Path) -> Path:
    days = _mk_cal_days("20261116", "20261221")
    repo = _mk_repo(tmp_path, days)
    shutil.copy(FIXTURE_LEDGER, repo / "data" / "alerts" / "alert_ledger.jsonl")
    return repo


def test_e4_replay_main_summary_missing_14_days(tmp_path):
    repo = _mk_replay_repo(tmp_path)
    # 12-18 23:30(当日各截止全过): A1 断档 12-01~12-18 = 14 个连续交易日缺失
    fs = cdg.check_mustreach_deliveries(repo, datetime(2026, 12, 18, 23, 30))
    keys = {f.key for f in fs}
    _chk(keys == {"mustreach:daily_summary_main"},
         f"回放段只有 A1 应告(A2-A4/A5 零误报): {keys}")
    f1 = next(f for f in fs if f.key == "mustreach:daily_summary_main")
    _chk(f1.level == "severe", f"A1 级别应 severe: {f1.level}")
    _chk("14 个交易日" in f1.title, f"A1 应计连续 14 个交易日缺失: {f1.title}")
    _chk("20261201" not in f1.title, "标题无需日期, 防误锚")
    # detail 带最近一档在台账日期(11-30, 事故前最后一档)
    _chk("20261130" in f1.detail or "2026-11-30" in f1.detail,
         f"detail 应带最近在档日 11-30: {f1.detail[:200]}")


def test_e4_replay_at_patrol_time_counts_13(tmp_path):
    repo = _mk_replay_repo(tmp_path)
    # 真实巡检时点 22:35(A1 截止 23:26 未过)→ 断言 T-1=12-17, 缺 12-01~12-17 = 13 天
    fs = cdg.check_mustreach_deliveries(repo, datetime(2026, 12, 18, 22, 35))
    keys = {f.key for f in fs}
    _chk(keys == {"mustreach:daily_summary_main"}, f"22:35 同样只有 A1: {keys}")
    f1 = fs[0]
    _chk("13 个交易日" in f1.title, f"22:35 在飞口径应计 13(不虚报 14): {f1.title}")


def test_e4_replay_daily_counts(tmp_path):
    """逐日计数: 断档段每个交易日运行, 连续缺失天数应 1→14 递增(每日报警语义)。"""
    days = _mk_cal_days("20261116", "20261221")
    repo = _mk_replay_repo(tmp_path)
    dec_days = [d for d in days if "20261201" <= d <= "20261218"]
    _chk(len(dec_days) == 14, f"12 月断档段应恰 14 个交易日: {dec_days}")
    for i, d in enumerate(dec_days, start=1):
        fs = cdg.check_mustreach_deliveries(repo, datetime.strptime(d, "%Y%m%d").replace(hour=23, minute=30))
        f1 = next((f for f in fs if f.key == "mustreach:daily_summary_main"), None)
        _chk(f1 is not None and f"{i} 个交易日" in f1.title,
             f"{d} 应计 {i} 个交易日缺失: {f1.title if f1 else '未告警'}")
        others = {f.key for f in fs} - {"mustreach:daily_summary_main"}
        _chk(others == set(), f"{d} A2-A5 不应误报: {others}")


# ──────────────── E5: 源码形状守卫(run() 注册三行 + 函数定义, 删注册必红) ────────────────
def test_e5_source_shape_run_registration():
    src = (ROOT / "scripts" / "check_data_gap_alerts.py").read_text(encoding="utf-8")
    for name in ("check_mustreach_deliveries", "check_mustreach_files", "check_mustreach_db"):
        _chk(f"def {name}(repo: Path, today: datetime)" in src, f"缺函数定义: {name}")
    # ast 提取 run() 源块, 断言三行注册(与 #240 同法, 防抄错函数体)
    tree = ast.parse(src)
    runfn = next(n for n in tree.body
                 if isinstance(n, ast.FunctionDef) and n.name == "run")
    run_src = ast.get_source_segment(src, runfn) or ""
    for name in ("check_mustreach_deliveries", "check_mustreach_files", "check_mustreach_db"):
        _chk(f"findings += {name}(repo, today)" in run_src,
             f"run() 缺注册行(删注册 = 看门狗静默失效): {name}")


def test_e5_no_dedup_key_path():
    """设计 §4.3: 告警键走 run_alerts 每日一发, 不传 notify dedup-key(防 O1 黑洞复发)。
    形状断言: mustreach 函数族源码中不出现 dedup-key 参数构造。"""
    src = (ROOT / "scripts" / "check_data_gap_alerts.py").read_text(encoding="utf-8")
    # 截出 mustreach 三函数源段
    i = src.index("def check_mustreach_deliveries")
    j = src.index("# ── 出口", i)
    seg = src[i:j]
    _chk("dedup-key" not in seg and "dedup_key" not in seg,
         "mustreach 函数族不得自行走 dedup-key 抑制通道(设计 §4.3)")
    _chk("mustreach:" in src, "告警键前缀 mustreach: 应存在")


# ──────────────── E6: A5 条件必达(signal_daily 有信号才必达一封信号邮件) ────────────────
def _mk_signal_db(repo: Path, rows: list[tuple]) -> None:
    conn = sqlite3.connect(repo / "data" / "sentiment.db")
    conn.execute("CREATE TABLE signal_daily (date TEXT, index_id TEXT, signal TEXT)")
    conn.executemany("INSERT INTO signal_daily VALUES (?,?,?)", rows)
    conn.commit()
    conn.close()


def test_e6_signal_email_conditional(tmp_path):
    days = _mk_cal_days("20261201", "20261218")
    repo = _mk_repo(tmp_path, days)
    # A1 在档(防 A1 混入断言), A5 无行; signal_daily 12-18 有信号行 → A5 必达, 应 warn
    _put_ledger(repo, [{"ts": "2026-12-18 18:00:00",
                        "subject": "[情绪速递·T日盘后] 2026-12-18 周五"}])
    _mk_signal_db(repo, [("20261218", "sw_801010", "buy")])
    fs = cdg.check_mustreach_deliveries(repo, datetime(2026, 12, 18, 23, 30))
    f5 = next((f for f in fs if f.key == "mustreach:signal_email"), None)
    _chk(f5 is not None and f5.level == "warn",
         f"有信号行且台账无 A5 → 应 warn: {[(f.key, f.level) for f in fs]}")
    # 无信号行(当日无信号 → 不发是设计内) → 不告警
    conn = sqlite3.connect(repo / "data" / "sentiment.db")
    conn.execute("DELETE FROM signal_daily WHERE date='20261218'")
    conn.commit()
    conn.close()
    fs = cdg.check_mustreach_deliveries(repo, datetime(2026, 12, 18, 23, 30))
    _chk(not any(f.key == "mustreach:signal_email" for f in fs),
         f"无信号行不应告警(条件必达): {[(f.key, f.title) for f in fs]}")


# ──────────────────── E7: C 族 DB 判据(MAX 落后 ≥2 交易日 → severe) ────────────────────
def _mk_metric_db(repo: Path, index_rows: list[tuple], metric_rows: list[tuple]) -> None:
    conn = sqlite3.connect(repo / "data" / "sentiment.db")
    conn.execute("CREATE TABLE IF NOT EXISTS index_daily (index_id TEXT, date TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS daily_metric (metric_id TEXT, date TEXT)")
    conn.execute("DELETE FROM index_daily")
    conn.execute("DELETE FROM daily_metric")
    conn.executemany("INSERT INTO index_daily VALUES (?,?)", index_rows)
    conn.executemany("INSERT INTO daily_metric VALUES (?,?)", metric_rows)
    conn.commit()
    conn.close()


def test_e7_c_family_stale_and_fresh(tmp_path):
    days = _mk_cal_days("20261201", "20261218")
    repo = _mk_repo(tmp_path, days)
    # us_dji 落后 2 交易日(12-16 → 12-18) → severe; 其余新鲜; gold 写周六(超前)不惩罚
    idx = [("us_dji", "20261216"), ("us_ixic", "20261218"), ("us_spx", "20261218"),
           ("us_ndx", "20261218")]
    met = [("us10y", "20261218"), ("gold", "20261219"), ("oil", "20261218"),
           ("us_futures_es_price", "20261218"),
           ("lhb_count", "20261218"), ("lhb_inst_net", "20261218"),
           ("a_fund_margin", "20261218")]
    _mk_metric_db(repo, idx, met)
    fs = cdg.check_mustreach_db(repo, datetime(2026, 12, 18, 22, 35))
    _chk([f.key for f in fs] == ["mustreach:us_index"],
         f"只有 us_index 应告(us_dji lag=2): {[(f.key, f.title) for f in fs]}")
    _chk(fs[0].level == "severe", f"C 族级别应 severe: {fs[0].level}")
    _chk("us_dji" in fs[0].detail and "20261216" in fs[0].detail,
         f"detail 应点名落后指标: {fs[0].detail[:150]}")
    # lag=1(12-17 → 12-18)不告(N=2 跨市场假日裕量)
    _mk_metric_db(repo, [("us_dji", "20261217"), ("us_ixic", "20261218"),
                          ("us_spx", "20261218"), ("us_ndx", "20261218")], met)
    fs = cdg.check_mustreach_db(repo, datetime(2026, 12, 18, 22, 35))
    _chk(fs == [], f"lag=1 在 N=2 裕量内不应告: {fs}")


def test_e7_us_futures_like_family(tmp_path):
    days = _mk_cal_days("20261201", "20261218")
    repo = _mk_repo(tmp_path, days)
    # us_futures_* 39 键整族 LIKE 查询: 族内最新 12-11(lag=5) → severe
    met = [("us_futures_es_price", "20261211"), ("us_futures_cl_price", "20261209"),
           ("us_futures_gc_price", "20261211"), ("gold", "20261218"), ("oil", "20261218"),
           ("us10y", "20261218"), ("lhb_count", "20261218"), ("lhb_inst_net", "20261218"),
           ("a_fund_margin", "20261218")]
    _mk_metric_db(repo, [("us_dji", "20261218"), ("us_ixic", "20261218"),
                          ("us_spx", "20261218"), ("us_ndx", "20261218")], met)
    fs = cdg.check_mustreach_db(repo, datetime(2026, 12, 18, 22, 35))
    _chk([f.key for f in fs] == ["mustreach:us_futures"],
         f"us_futures 族 LIKE 查询应告: {[(f.key, f.title) for f in fs]}")
    _chk("5 个交易日" in fs[0].title, f"应计族内 MAX lag=5: {fs[0].title}")
    # 零行 → 「无任何数据」(采集从未成功/指标名变更)
    met2 = [r for r in met if not r[0].startswith("us_futures_")]
    _mk_metric_db(repo, [("us_dji", "20261218"), ("us_ixic", "20261218"),
                          ("us_spx", "20261218"), ("us_ndx", "20261218")], met2)
    fs = cdg.check_mustreach_db(repo, datetime(2026, 12, 18, 22, 35))
    _chk(any(f.key == "mustreach:us_futures" and "无任何数据" in f.title for f in fs),
         f"us_futures 零行应告无任何数据: {[(f.key, f.title) for f in fs]}")


def test_e7_single_metric_zero_rows(tmp_path):
    days = _mk_cal_days("20261201", "20261218")
    repo = _mk_repo(tmp_path, days)
    # a_fund_margin 零行(指标名变更形态) → 点名「无任何数据」
    met = [("us10y", "20261218"), ("gold", "20261218"), ("oil", "20261218"),
           ("lhb_count", "20261218"), ("lhb_inst_net", "20261218")]
    _mk_metric_db(repo, [("us_dji", "20261218"), ("us_ixic", "20261218"),
                          ("us_spx", "20261218"), ("us_ndx", "20261218")], met)
    fs = cdg.check_mustreach_db(repo, datetime(2026, 12, 18, 22, 35))
    f = next((x for x in fs if x.key == "mustreach:a_fund_margin"), None)
    _chk(f is not None and "无任何数据" in f.title,
         f"a_fund_margin 零行应点名无任何数据: {[(x.key, x.title) for x in fs]}")
    # 主库文件缺失 → 整族静默(由既有 checker 报主库, 不重复刷屏)
    os.remove(repo / "data" / "sentiment.db")
    fs = cdg.check_mustreach_db(repo, datetime(2026, 12, 18, 22, 35))
    _chk(fs == [], f"主库缺失应由既有 checker 报, 本族不应重复: {fs}")


# ──────────── E8: B 族文件判据(B1/B2 severe; B3 news 6h warn; B4 lab 19:00 warn) ────────────
def _touch(path: Path, dt: datetime) -> None:
    ts = dt.timestamp()
    os.utime(path, (ts, ts))


def _fresh_news_lab(sdir: Path, now: datetime) -> None:
    """铺满新鲜的 B3/B4 产物, 让 B1/B2 用例只暴露目标变量。

    2026-12-25 P1-4: news 内容下限上线后, `{}` 不再算「新鲜」(date/news 校验会 warn);
    夹具改为真实形态(date=当日 + 40 条), 仍只让目标变量暴露。
    """
    news = sdir / "news_digest.json"
    news.write_text(json.dumps({"date": now.strftime("%Y-%m-%d"),
                                "news": [{"title": f"n{i}"} for i in range(40)]}),
                    encoding="utf-8")
    _touch(news, now - timedelta(hours=2))
    (sdir / "lab").mkdir(exist_ok=True)
    lab = sdir / "lab" / "signal_summary.json"
    lab.write_text("{}", encoding="utf-8")
    _touch(lab, now.replace(hour=19, minute=30))


def _valid_brief(date: str) -> dict:
    """daily_brief 正常形态(2026-12-25 P1-4 内容下限: 正文展平须 >=200 字符)。"""
    return {"meta": {"date": date},
            "text": {"review": "x" * 100, "trend": "y" * 100,
                     "watch": "z" * 100, "risk": "w" * 100}}


def test_e8_b1_summary_history(tmp_path):
    days = _mk_cal_days("20261201", "20261218")
    repo = _mk_repo(tmp_path, days)
    sdir = repo / "static-site" / "data"
    now = datetime(2026, 12, 18, 22, 35)
    _fresh_news_lab(sdir, now)
    (sdir / "daily_brief.json").write_text(
        json.dumps(_valid_brief("20261218")), encoding="utf-8")
    # 新鲜(items[0].date=当日) → 不告
    (sdir / "summary_history.json").write_text(
        json.dumps({"items": [{"date": "20261218", "v": 1}]}), encoding="utf-8")
    fs = cdg.check_mustreach_files(repo, datetime(2026, 12, 18, 22, 35))
    _chk(fs == [], f"B1 新鲜不应告: {fs}")
    # 落后 5 交易日 → severe
    (sdir / "summary_history.json").write_text(
        json.dumps({"items": [{"date": "20261211", "v": 1}]}), encoding="utf-8")
    fs = cdg.check_mustreach_files(repo, datetime(2026, 12, 18, 22, 35))
    _chk([f.key for f in fs] == ["mustreach:summary_history"],
         f"B1 落后应告: {[(f.key, f.title) for f in fs]}")
    _chk(fs[0].level == "severe", f"B1 级别应 severe: {fs[0].level}")
    _chk("5 个交易日" in fs[0].title, f"B1 应计 5: {fs[0].title}")
    # 文件缺失 → severe(按该产品缺报, 不级联)
    os.remove(sdir / "summary_history.json")
    fs = cdg.check_mustreach_files(repo, datetime(2026, 12, 18, 22, 35))
    _chk(any(f.key == "mustreach:summary_history" and "缺报" in f.title for f in fs),
         f"B1 缺文件应告缺报: {[(f.key, f.title) for f in fs]}")


def test_e8_b2_daily_brief(tmp_path):
    days = _mk_cal_days("20261201", "20261218")
    repo = _mk_repo(tmp_path, days)
    sdir = repo / "static-site" / "data"
    now = datetime(2026, 12, 18, 22, 35)
    _fresh_news_lab(sdir, now)
    (sdir / "summary_history.json").write_text(
        json.dumps({"items": [{"date": "20261218"}]}), encoding="utf-8")
    # B2 截止 23:10 → 22:35 断言 T-1=12-17; 当日已写(12-18) → 超前不告
    (sdir / "daily_brief.json").write_text(
        json.dumps(_valid_brief("20261218")), encoding="utf-8")
    fs = cdg.check_mustreach_files(repo, datetime(2026, 12, 18, 22, 35))
    _chk(fs == [], f"B2 当日已写不应告(超前天然通过): {fs}")
    # meta.date=12-11(落后应到日 12-17 达 4 交易日) → severe
    (sdir / "daily_brief.json").write_text(
        json.dumps({"meta": {"date": "20261211"}}), encoding="utf-8")
    fs = cdg.check_mustreach_files(repo, datetime(2026, 12, 18, 22, 35))
    _chk([f.key for f in fs] == ["mustreach:daily_brief_json"],
         f"B2 落后应告: {[(f.key, f.title) for f in fs]}")
    _chk(fs[0].level == "severe" and "4 个交易日" in fs[0].title,
         f"B2 应 severe 计 4: {fs[0].level} {fs[0].title}")
    # 文件缺失 → severe
    os.remove(sdir / "daily_brief.json")
    fs = cdg.check_mustreach_files(repo, datetime(2026, 12, 18, 22, 35))
    _chk(any(f.key == "mustreach:daily_brief_json" and "缺报" in f.title for f in fs),
         f"B2 缺文件应告缺报: {[(f.key, f.title) for f in fs]}")


def test_e8_b3_news_and_b4_lab(tmp_path):
    days = _mk_cal_days("20261201", "20261218")
    repo = _mk_repo(tmp_path, days)
    sdir = repo / "static-site" / "data"
    (sdir / "summary_history.json").write_text(
        json.dumps({"items": [{"date": "20261218"}]}), encoding="utf-8")
    (sdir / "daily_brief.json").write_text(
        json.dumps(_valid_brief("20261218")), encoding="utf-8")
    now = datetime(2026, 12, 18, 22, 35)  # 周五(工作日)
    # B3: mtime 2h 前 → 新鲜; B4: lab 19:30 → 新鲜(2026-12-25 P1-4: news 须 date=当日+>=5 条)
    news = sdir / "news_digest.json"
    news.write_text(json.dumps({"date": "2026-12-18",
                                "news": [{"title": f"n{i}"} for i in range(40)]}),
                    encoding="utf-8")
    _touch(news, now - timedelta(hours=2))
    (sdir / "lab").mkdir()
    lab = sdir / "lab" / "signal_summary.json"
    lab.write_text("{}", encoding="utf-8")
    _touch(lab, now.replace(hour=19, minute=30))
    fs = cdg.check_mustreach_files(repo, now)
    _chk(fs == [], f"B3/B4 新鲜不应告: {fs}")
    # B3: mtime 7h 前(15:35) → warn; B4: lab mtime 18:00 → warn
    _touch(news, now - timedelta(hours=7))
    _touch(lab, now.replace(hour=18, minute=0))
    fs = cdg.check_mustreach_files(repo, now)
    keys = {f.key: f for f in fs}
    _chk(set(keys) == {"mustreach:news_digest", "mustreach:lab_data"},
         f"B3/B4 滞后应各告一条: {[(f.key, f.title) for f in fs]}")
    _chk(keys["mustreach:news_digest"].level == "warn", "B3 应 warn 低档")
    # 2026-12-25 P1-4: 标题收敛为「异常 N 项」, 具体小时数在 detail(仍断言可追溯)
    _chk("7" in keys["mustreach:news_digest"].detail,
         f"B3 应报 7 小时: {keys['mustreach:news_digest'].detail}")
    _chk(keys["mustreach:lab_data"].level == "warn", "B4 应 warn 低档")
    # B3 周末不判(设计 §2 表: 工作日 mtime 滞后 >6h)
    fs = cdg.check_mustreach_files(repo, datetime(2026, 12, 19, 12, 0))
    _chk(fs == [], f"周末 B 族不应告(非交易日): {fs}")


# ──────────────────── 断言计数下限自检(防 0 断言假绿) ────────────────────
def test_zzz_assertion_floor():
    _chk(_N[0] >= _MIN_ASSERTIONS,
         f"断言计数 {_N[0]} < 下限 {_MIN_ASSERTIONS}(疑似用例没真跑)")
    print(f"[mustreach-watchdog] 共执行断言 {_N[0]} 条")
