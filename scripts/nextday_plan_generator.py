#!/usr/bin/env python3
"""nextday_plan_generator.py - 次日买入计划生成器(PRD 阶段一 §3/§6, 干跑模式 AUTO_EXEC_ON=false)

目的:
    每天盘后(launchd com.trade.nextday-plan)生成次日(T+1)买入计划:
      ①复用首页 AI建议同一条选取链(K=1 每日 top1)选出当日信号, 输出 data/nextday_plan.json
      ②把计划写进 static-site/data/auto_trade_steps.json(行为级状态机, seq1 挂单行为 pending,
        §6.2 全字段)
      ③同步两树 static-site/data/ + R2(upload_r2 upload-data-files, §22 三步同步)
      ④通知(邮件+飞书, 复用 notify.send 链路)
    干跑模式: 本阶段只生成计划+通知书, 不连 easytrader 不真实下单(AUTO_EXEC_ON=false, PRD §8/§9)。

方法口径(2026-09-10 方案A根治, 设计缺口: 原实现从 signal_kelly_trades.json 选 signal_date==T,
但主回测 KELLY_BUY_NEXTDAY=1 口径下买价=次日开盘价, 今日信号永远不在 trades 里 → 定时跑必出
空计划误导。方案A(用户拍板): 生成器改走首页同一条路 = signal_daily 当日信号 + 冻结表 top1 ETF):
    - 信号源 = sentiment.db signal_daily 当日(T)全部信号, 排除 s.* 情绪分(与首页查询
      app/queries.py L1123-1128 一致), 再只取买信号 BUY_SIGNALS={buy,buy_aux,buy_special,
      buy_backup}(buy_special_filtered 归一为 buy_special, 与 queries._AI_MACRO_BUY_SIGNALS 一致)
    - top1 判定 = 冻结表 data/signal_kelly_etf_freeze.json(key=date|index_id|signal)命中
      → 冻结 code 为权威 top1(_bk_top); 未命中 → 前端 _topEtfByScore 同构(纯 max(track_score),
      平手回退 similarity)。track_score 命中冻结时取冻结表冻结分(2026-09-18 ③ 随信号日 T 固化,
      不随 board_etf_map 双树/重生值漂移, 3 版本漂移根因②), 未命中取 board_etf_map 注入值
      (与首页 overview 逐位一致)。
    - 降亏过滤 = 首页同款(queries._ai_macro_hit_filters, ctx 与 overview 完全同构) ∩ S06
      基座成员集(s06.filters_for_date(T) True 键; 快照缺行 fail-open 放行)。a9 基座补
      bullAuxBackupStop 前端分支(buy_aux/buy_backup × hs300 四档=牛市·主升)。
    - K=1 默认保留 = kelly 排序准则(track_score DESC → rating high>mid>low → signal
      buy_backup>buy>buy_aux>buy_special → buy_date ASC), 与首页 AI建议 top1 一致。
    - buy_date = T 的下一个交易日(权威交易日历 data/trade_dates.txt, §11.4 长假处理)
    - prev_close = 该 etf T 日收盘(etf_daily, 即挂单价上限; 与首页 etf_close 同源同口径)
    - amount = 每日资金池 1 万等分(K=1 即 1 万)
    - 双校验: ① prev_close>0 非停牌(信号日 T 有成交, 挂单价上限有效) ② 伪跳空剔除真口径
      (次日 open / 信号日收盘 - 1, |gap|>20% 剔除; 与回测 PSEUDO_GAP_EXCLUDE 同式; 信号日收盘 =
      etf_daily 该 etf T 日 close, 次日 open = etf_daily 该 etf T+1 日 open)
    - T+1 开盘价未入库(当日计划, 次日未开盘)时跳过该剔除, 留 9:26 nextday_gap_check 二次兜底

输入依赖:
    - <REPO>/data/sentiment.db signal_daily  (当日信号, 首页同源)
    - <REPO>/data/signal_kelly_etf_freeze.json(冻结表, key=date|index_id|signal → top1 ETF)
    - <REPO>/data/signal_stats.json           (评级 10d score, 首页同源)
    - <REPO>/config/indicators.yaml          (指数 market 归类, 首页同源)
    - <REPO>/static-site/data/kelly_mode_s06_state.json(S06 动态基座快照, 20:35 每日重生)
    - <REPO>/static-site/data/kelly_loss_features.json(降亏特征, ai_macro 内部读取)
    - <REPO>/data/board_etf_map.json         (每信号 ETF 候选映射, 首页同源)
    - <REPO>/data/etf_national_team.db etf_daily(取标的 T 日收盘 -> 挂单价上限 + 交易日集合)
    - <REPO>/data/trade_dates.txt            (权威交易日历, buy_date 下一交易日)
输出:
    - data/nextday_plan.json(本地权威: {date, plan:[{etf_code,etf_name,prev_close,amount,signal,track_score,signal_date,buy_date}]}; 空计划 {date, empty:true, empty_reason: no_buy_signal|not_in_universe|no_next_trading_day, empty_detail?: 细分说明})
    - static-site/data/nextday_plan.json(用户页面可见, 同内容)
    - static-site/data/auto_trade_steps.json({schema_version:"v1", steps:[...]}, 幂等: 同 date 已存在且 etf_code 一致则跳过, 漂移则删旧行重写)
关键参数(常量, 与 kelly_posrating/前端逐位对齐, 改参数必须同步 §22):
    - K=1(默认;`--k N` 实验档,K>1 时计划输出 N 项并带 k_cap/k_rank,云上仍默认 K=1;
      K>1 按 etf_code 去重, 同标的多信号只保留排序最优一档, 空位由后续不同标的递补),
      BUY_AMOUNT=10000(每档 1 万,与 K 档回测口径一致), PSEUDO_GAP=signal_kelly_backtest.PSEUDO_GAP_EXCLUDE(伪跳空剔除阈值同源)
复现命令:
    REPO=/Users/linhuichen/code/trade-data GIT_REPO=/Users/linhuichen/code/trade python3 scripts/nextday_plan_generator.py --date 20260910 --dry-run
    # --dry-run 只计算打印不落盘不发通知(自测); 无 --date 取今天; 无 --dry-run 会落盘两树+R2+通知
    REPO=/Users/linhuichen/code/trade-data GIT_REPO=/Users/linhuichen/code/trade python3 scripts/nextday_plan_generator.py   # launchd 同款(真跑)
    # 数据未就绪(缺当日收盘价)退出非 0(退出码 2, fail-closed 阻塞 + 告警, 不再 FORCE 用前日价)
    # 计划非空但算不出 D+10 卖出日(交易日历截断)退出非 0(退出码 3, 不落计划/行为链、不发计划通知,
    #   由 nextday_plan.sh rc≠0 → ops_legacy_events fail → notify critical 告警; P0-3 2026-12-23)
"""
import argparse
import hashlib
import json
import os
os.environ.setdefault("NOTIFY_SOURCE", os.path.basename(__file__))  # #245 批2 W1: 台账 source 溯源
import re
import subprocess
import sys
import sqlite3
import time
from datetime import datetime, date
from pathlib import Path

# 运行根(#384 批4): 两根单源 —— 数据侧 pick_repo.data_root(), 代码侧 pick_repo.code_root();
# 不再自建 REPO/GIT_REPO env 解析(env 优先级与读侧守卫在 pick_repo 内统一)。
sys.path.insert(0, str(Path(__file__).absolute().parent))
from pick_repo import code_root, data_root  # noqa: E402
ROOT = code_root()  # #384 批5: 代码根委托 code_root()(原 __file__ resolve, 语义同)
REPO = data_root()
GIT_REPO = code_root()
PY = os.environ.get("PY", str(code_root() / ".venv" / "bin" / "python"))
SCRIPT_DIR = Path(__file__).resolve().parent

sys.path.insert(0, str(REPO))  # 优先 REPO(实时数据侧; app 经 symlink 读 trade, __file__ 不 resolve → data 路径落 REPO)
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(SCRIPT_DIR))

import kelly_posrating as kp  # noqa: E402  (复用 S06Resolver + _tds_fade_spec_hit(bullAuxBackupStop))
from app import queries as appq  # noqa: E402  (首页 AI建议同款: etf_for/_etf_freeze/_align_home_top1_to_backtest/_ai_macro_*)
from app.collector.fetchers import load_config  # noqa: E402  (indicators.yaml indicator.market 归类)
from signal_kelly_backtest import PSEUDO_GAP_EXCLUDE  # noqa: E402  (伪跳空阈值同源, 不各写一个数)
from notify_sent import notify_state  # noqa: E402  (#241 Pattern B/W2: 三态判据, 同 notify_sent 唯一实现)
from delivery_evidence import (evidence_stage, capture_loaded, capture_event, capture_identity, capture_write, capture_sql_rows)
from util_atomic import atomic_write_json  # noqa: E402  (原子写公共模块, 2026-09-22 非 kelly 链路统一)
from exec_steps import merge_doc_extras  # noqa: E402  (F5: 保留 executor 追加的 events, append-only)
def _fallback_lock_paths_from_env(include_domains=False):  # noqa: D401
    return []


def _fallback_build_lock_timeout_diag(exc, *, lock_path, log_path, date_tag,  # noqa: D401
                                      lock_paths=None,
                                      subject_prefix="[告警]", source="", file_names=None,
                                      limit=2000, probe=None, deadline=None):
    """r2_lock_probe 不可用时的降级占位: 不探锁, 只吐一句简单文案。

    形参必须与 r2_lock_probe.build_lock_timeout_diag 对齐(含 deadline)。
    2026-12-03 复审: 调用点带 deadline= 而占位缺该形参 ⇒ TypeError, 被外层 except 吞成
    「等锁诊断不可用」二次降级告警 ⇒ 占位永远走不到, 违背降级设计的本意。deadline 在本实现
    无实际用途(不探测锁), 仅为签名兼容。
    """
    _to = getattr(exc, "timeout", "?")
    _src = f"{source}: " if source else ""
    return (
        f"⚠ {_src}R2 上传超时({_to}s); 等锁诊断模块 r2_lock_probe 不可用, 无法给出等锁/持锁细节",
        f"{subject_prefix} 超时 {date_tag}",
        f"{_src}R2 upload-data-files 超时({_to}s), 本地已落盘但 R2 未同步。"
        f"等锁诊断模块不可用(r2_lock_probe 未能导入)。<br>日志: {log_path}",
    )


def _load_lock_probe():
    """C 方案(2026-10-23): 等锁超时诊断, 只读 lsof + 子进程输出尾段。

    A 方案后上传可能走全局锁或小锁 ⇒ 诊断逐把探测(lock_paths_from_env), 不只看全局锁。
    辅助模块缺失(新文件还没同步到云上)/导入异常也不得让生成器 import 期直接崩(fail-safe),
    退化为占位实现: 仍吐一句简单文案 ⇒ 超时路径照样有告警(与 upload_r2.py 同款兜底)。
    抽成函数是为了让「导入失败 ⇒ 占位」这一分支可被用例确定性触发(monkeypatch sys.modules)。
    """
    try:
        from r2_lock_probe import build_lock_timeout_diag, lock_paths_from_env  # noqa: E402
        return build_lock_timeout_diag, lock_paths_from_env
    except Exception:  # noqa: BLE001
        return _fallback_build_lock_timeout_diag, _fallback_lock_paths_from_env


build_lock_timeout_diag, lock_paths_from_env = _load_lock_probe()

K = 1                       # K 档(每日 top1, 与首页 AI仓位建议默认 K=1 一致)
BUY_AMOUNT = 10000          # 每日资金池 1 万等分
BACKFILL_WINDOW_DAYS = 10   # 历史持仓回填窗口(最近 N 个交易日, #106; 窗口起点随每日前移, 已过期组滑出不删只不再补)
SNAPSHOT_FILE = "signal_kelly_day_snapshot.json"  # 首页历史信号冻结快照(固化时点完整 top-K 排序结果, §22/§24 数据一致性)
SNAPSHOT_DAYS = 30          # 快照覆盖首页 signals_today 展示窗口(近30交易日, §23.15 覆盖对齐展示范围)
PSEUDO_GAP = PSEUDO_GAP_EXCLUDE  # 伪跳空剔除阈值(与 signal_kelly_backtest.PSEUDO_GAP_EXCLUDE 同源同常量, 不各写一个数)
LOG_TAG = "[nextday_plan]"
BUY_SIGNALS = {"buy", "buy_aux", "buy_special", "buy_backup"}  # 与 queries._AI_MACRO_BUY_SIGNALS 同源
_RATING_RANK = {"high": 0, "mid": 1, "low": 2, "": 3}
_SIG_RANK = {"buy_backup": 0, "buy": 1, "buy_aux": 2, "buy_special": 3, "": 9}


def log(msg):
    print(f"{LOG_TAG} {msg}", flush=True)


def _severe_alert(subject, body, timeout=60):
    """严重失败告警(notify.py --severe, 带 dedup 防轰炸)。

    F2(2026-09-10): 生成器内 R2 上传失败/写盘失败等「会让线上停滞」的失败不再静默只 log,
    调 notify.py --severe 告警 + 最终退出码非 0(进程非 0 交 nextday_plan.sh 包装层兜底)。

    正常入口由 tracked_operation 聚合，py/sh 共享运行令牌和事件回执；包装层只补失败渠道。
    无 operation 上下文的 helper-only 历史调用保留 nextday_plan_fail 兼容路径。

    timeout(2026-12-03 F1 复审): notify 子进程上限(默认 60s 老行为不变)。R2 超时收尾路径
    传 _R2_ALERT_TIMEOUT_S(35s), 保证诊断+告警落在 systemd 600s 硬墙内。
    """
    from ops_legacy_events import operation_failure
    if operation_failure(subject, body):
        return  # actual entrypoint emits once at completion, wrapper shares its token
    log_path = REPO / "data" / "logs" / "nextday_plan_launchd.log"
    cmd = [PY, str(SCRIPT_DIR / "notify.py"), subject, body,
           "--severe", "--from-prefix", "[告警]",
           "--alert-issue", subject, "--alert-log", str(log_path),
           "--dedup-key", "nextday_plan_fail", "--dedup-window", "3600"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        # #241 Pattern B / W2(2026-10-10): fire-and-forget, 仅把无判别力的 rc 换为可读三态。
        _st = notify_state((r.stdout or "") + "\n" + (r.stderr or ""))
        log(f"severe 告警 state={_st} rc={r.returncode}")
    except Exception as e:
        log(f"⚠ severe 告警调用异常(无法送达): {e}")


def _load_json(name: str, base: Path):
    p = base / name
    if not p.exists():
        raise FileNotFoundError(f"输入产物缺失: {p}")
    with p.open("r", encoding="utf-8") as f:
        return capture_loaded(name, json.load(f), resolved_path=str(p.absolute()))


def _etf_daily_dates(db_path: Path) -> list[str]:
    """etf_daily 全部交易日(升序)。etf_daily 只含历史有行情日期(不含未来)。"""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        cur = con.cursor()
        cur.execute("SELECT DISTINCT date FROM etf_daily ORDER BY date")
        return [r[0] for r in cur.fetchall()]
    finally:
        con.close()


def _etf_latest_date(db_path: Path, etf_code: str) -> str | None:
    """etf_daily 该 etf 的最新交易日(无则 None)。用于计划内逐只就绪 gate(#38)。"""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        cur = con.cursor()
        cur.execute("SELECT MAX(date) FROM etf_daily WHERE etf_code=?", (etf_code,))
        row = cur.fetchone()
        capture_loaded("etf_daily", row, snapshot_scope="single_query_rows", resolved_path=str(db_path.absolute()))
        return row[0] if row and row[0] else None
    finally:
        con.close()


def _plan_stale_codes(db_path: Path, plan: list[dict], T: str) -> list[str]:
    """计划内 ETF 最新日 < T 的 etf_code 列表(就绪 gate: 计划内每只 ETF 最新日须 == T)。

    #38 根治: 原 gate 用全局 max date(任一 ETF 到 T 就放行), 计划内停在旧日的 ETF(如 159880
    停在 09-14)被纳入 → prev_close 非 T 日收盘失真。改为逐只校验计划内 etf_code 最新日。
    """
    codes = sorted({str(p.get("etf_code") or "") for p in plan if p.get("etf_code")})
    return [c for c in codes if (_etf_latest_date(db_path, c) or "") < T]


def _trade_calendar_dates(db_path: Path) -> list[str]:
    """权威交易日历(含未来, up to 当年): data/trade_dates.txt(akshare tool_trade_date_hist_sina 缓存)。

    用于确定 buy_date 下一交易日: T 是今天时 etf_daily 里没有 > T 的日期(今天之后的数据还没产生),
    必须用交易日历推算下一交易日(§11.4 长假/调休: 交易日历已含, 取 > T 的最小工作日即可)。
    """
    cands = []
    for base in (db_path.parent, ROOT / "data", REPO / "data"):
        p = base / "trade_dates.txt"
        if p.exists():
            try:
                text = p.read_text()
                capture_loaded("trade_calendar", text, resolved_path=str(p.absolute()), snapshot_scope="decoded_text")
                cands = sorted({line.strip() for line in text.splitlines() if line.strip()})
                if cands:
                    return cands
            except Exception:
                continue
    return cands


def _prev_close(db_path: Path, etf_code: str, on_or_before: str):
    """etf_daily 该 etf <= on_or_before 最近一天 close(T 日收盘=挂单价上限)。"""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        cur = con.cursor()
        cur.execute(
            "SELECT date, close FROM etf_daily WHERE etf_code=? AND date<=? ORDER BY date DESC LIMIT 1",
            (etf_code, on_or_before),
        )
        row = cur.fetchone()
        capture_loaded("etf_daily", row, snapshot_scope="single_query_rows", resolved_path=str(db_path.absolute()))
        if row is None:
            return None, None
        return row[0], (float(row[1]) if row[1] is not None else None)
    finally:
        con.close()


def _next_open(db_path: Path, etf_code: str, after_date: str):
    """etf_daily 该 etf > after_date 最近一天 open(T+1 开盘价, 伪跳空校验分子)。

    返回 open(float) 或 None。与回测 signal_kelly_backtest._batch_load_etf_prices 同款过滤
    (etf_name<>etf_code 排除盘中占位假数据行 + open 非空)。T+1 开盘价只在 T+1 日 20:07
    etf_national_team 采集后入库; 当日计划(次日未开盘)查不到 → 返回 None(留 9:26
    nextday_gap_check 二次剔除, 语义=「还没开盘」不是「无数据」)。
    """
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        cur = con.cursor()
        cur.execute(
            "SELECT open FROM etf_daily WHERE etf_code=? AND date>? "
            "AND etf_name<>etf_code AND open IS NOT NULL ORDER BY date ASC LIMIT 1",
            (etf_code, after_date),
        )
        row = cur.fetchone()
        capture_loaded("etf_daily", row, snapshot_scope="single_query_rows", resolved_path=str(db_path.absolute()))
        if row is None:
            return None
        return float(row[0])
    finally:
        con.close()


def _next_trading_day(dates: list[str], t: str) -> str:
    """取 > t 的最小日期(下一交易日)。t 在集合内则取下一个; t 为最后一天则返回 None。"""
    for d in dates:
        if d > t:
            return d
    return None


def _nth_trading_day_after(dates: list[str], t: str, n: int) -> str:
    """取 > t 的第 n 个交易日(PRD §6.2 seq5 D+10 卖出日, 与回测 A 模式 hold_days=10 同口径:
    卖出日 = 信号日后第 10 个交易日。买入日 = 信号日次日(D+1=买入日), D+10 卖出 = 含买入日共持有 10 个交易日)。
    即 9/4 信号 → 9/7 买入 → 9/18 卖出(非 9/21, 后者是误按"买入日后第10"算的)。n=0 返回 _next_trading_day 同款。"""
    cnt = 0
    for d in dates:
        if d > t:
            cnt += 1
            if cnt >= n:
                return d
    return None


def _plan_sell_dates(trade_dates: list[str], plan: list[dict]) -> list[str]:
    """计划内每条标的的 D+10 卖出日(与 plan 顺序一一对应; 算不出返回 "")。

    P0-3 fail-fast(2026-12-23): 交易日历截断(2027 日历未补齐, 2026-12-23 事故)时
    _nth_trading_day_after 返回 None —— 主链必须据此阻塞, 不再把空卖出日写进
    auto_trade_steps(seq5 sell_date null)并发「明日买入计划」。
    """
    out = []
    for p in (plan or []):
        sd = str(p.get("signal_date") or "")
        # signal_date 空 = 计划条目不可执行(不得拿空串去数「第 10 个交易日」——那样会返回
        # 日历里第 10 个日期这种看似合理的错值, 静默错比明确空更危险)
        out.append((_nth_trading_day_after(trade_dates, sd, 10) or "")
                   if (trade_dates and sd) else "")
    return out


def _today():
    return date.today().strftime("%Y%m%d")


def _shares_planned(amount: float, price: float) -> int:
    """100 份整数倍向下取整(§6.6: 10000÷昨收 向下取整到 100 份整数倍)。"""
    if price <= 0:
        return 0
    return int(amount / price / 100) * 100


# 标准行为序号集(PRD §6.2 时间线): 1=09:15挂单 2=09:25竞价判定 3=14:57尾盘兜底 5=D+10卖出
STANDARD_SEQS = (1, 2, 3, 5)


def _build_steps_for_plan(p, now: str, sell_date: str) -> list[dict]:
    """某计划条目的完整行为链(PRD §6.2 时间线, 用户「兜底买入步骤什么时候显示」诉求的产物)。

    seq1 09:15 挂单(昨收限价单) / seq2 09:25 竞价判定(低开按开盘价成交, 高开等回落) /
    seq3 14:57 尾盘兜底(未成交撤单改市价) / seq5 D+10 卖出(A 模式持有 10 个交易日到期, 独立行)。
    全部 status=pending 待执行, 由前端按时钟推进展示(干跑阶段不写回执行状态)。
    seq1 trigger_note 附带「竞价档」可选操作提示(2026-09-22 用户拍板: 加提示, 默认档不变):
    默认档 = 9:15 按昨收价挂限价买单(金额/份数以 trigger_note 拼出的真实数字为准);
    竞价档(可选) = 9:15-9:25 改挂昨收上浮 2% 的高价限价单(仍买同金额同份数),
    集合竞价统一以开盘价成交, 两档只在「高开」时有区别(低开都按开盘价成交), 默认档不用改;
    回测全史十年竞价档较默认档多 +2,254 元(+1.44%)。来源: docs/auto-trade/nextday-buy-mix-table-20260922.md。
    """
    code = str(p.get("etf_code") or "")
    name = str(p.get("etf_name") or "")
    price = p.get("prev_close")
    amount = p.get("amount")
    shares = _shares_planned(amount, price) if (amount and price) else None
    buy_date = str(p.get("buy_date") or "")
    base = {
        "date": buy_date,
        "etf_code": code,
        "etf_name": name,
        "amount": amount,
        "shares_planned": shares,
        "status": "pending",
        "status_text": "待执行",
        "signal": p.get("signal") or "",
        "track_score": p.get("track_score"),
        "updated_at": now,
    }
    share_str = str(shares) if shares is not None else "全部"
    bid_price = round(price * 1.02, 3) if price else None  # 竞价档(可选)挂单价 = 昨收上浮 2%
    seq1 = dict(base, **{
        "seq": 1, "time_slot": "09:15", "action": "buy", "order_price": price,
        "expected_range": f"低开按开盘价成交; 高开等回落至 {price} 或尾盘兜底",
        "decision": f"9:25 集合竞价: O ≤ {price}? 是→按O成交; 否→高开等回落触及 {price}; 14:57 仍未触及→撤单市价兜底",
        "trigger_note": f"默认档: 9:15 按昨收价 {price} 元挂限价买单 {shares} 份(金额 {amount} 元), 9:25 集合竞价撮合(干跑阶段只生成计划, 不真实下单)。竞价档(可选): 9:15-9:25 改挂 {bid_price} 元高价限价单(仍买 {shares} 份 / {amount} 元), 集合竞价统一按开盘价成交, 历史比默认档多赚 +2,254 元(+1.44%)。两档只在「高开」时有区别(低开都按开盘价成交), 默认档不用改。",
    })
    seq2 = dict(base, **{
        "seq": 2, "time_slot": "09:25", "action": "buy", "order_price": price,
        "expected_range": f"开盘 O ≤ 昨收 {price} → 按 O 成交; 高开 → 等回落触及 {price} 或尾盘兜底",
        "decision": f"decision A: 开盘 O ≤ 昨收 {price}? 是→按 O 成交(更低更优); 否→高开等回落触及 {price}, 14:57 未触及→撤单市价兜底",
        "trigger_note": "9:25 集合竞价撮合判定: 开盘价 ≤ 昨收即按开盘价成交; 高开则限价单挂盘面等回落触价自动成交",
    })
    seq3 = dict(base, **{
        "seq": 3, "time_slot": "14:57", "action": "buy", "order_price": price,
        "expected_range": f"14:57 仍未触及 {price} → 撤单改市价兜底买入(保证今日资金投出)",
        "decision": f"decision C: 已成交? 是→无事; 否→14:57 撤未成交单改市价买入(挂昨收+尾盘兜底为默认档, PRD §4.4)",
        "trigger_note": "尾盘兜底: 日内未回落触及挂单价, 撤未成交限价单, 改按当时市价买入保证今日投出资金",
    })
    seq5 = dict(base, **{
        "seq": 5, "time_slot": f"D+10 14:58", "action": "sell", "order_price": None,
        "sell_date": sell_date,  # 结构化键(YYYYMMDD): 前端 _atFindSellDue 按 today>=sell_date 判卖出到期, 防 D+1 提前叫卖
        "expected_range": f"第 10 个交易日({sell_date})收盘市价卖出 {share_str} 份",
        "decision": f"decision D: 到 A 模式到期日(D+10, {sell_date})? 是→市价卖出全部份额; Phase1 提醒手动 / Phase2 自动",
        "trigger_note": f"A 模式固定 10 个交易日到期: 卖出日 {sell_date}, 收盘市价卖出 {share_str} 份; Phase1 提醒手动 / Phase2 自动",
    })
    return [seq1, seq2, seq3, seq5]


def _backfill_missing_seqs(steps: list, trade_dates: list[str], now: str, run_date: str = "") -> bool:
    """迁移逻辑(需求①): 已存在 seq1 但缺 seq2/3/5 的 date|etf 组自动补完整链。

    只对 date|etf 组内有 seq1 的组补(说明该日真实生成了计划), 不丢已有 seq1 状态,
    已有 seq 不重复追加(幂等)。返回是否写入了新行。

    P0-3 同类收口(2026-12-23): 算不出 D+10 卖出日的遗留组(交易日历末尾窗口/日历不足)
    跳过该组并 log, 不写 seq5 sell_date=null —— 下游 nextday_exec 用 `sell_date or date`
    回退会把 null 误判成当日到期。与主链计划 fail-fast 的区别: 主链不可执行=整轮非零退出,
    历史迁移只放弃补该组, 不阻断整轮。

    #428 到期门槛(2026-12-24): 卖出日已过(早于运行日)的组是早已到期的旧持仓, 不再补出
    「待执行」卖出行(防日历补齐后补出过期卖出行)。运行日取显式注入的 run_date,
    未注入时从 now(YYYY-MM-DD HH:MM:SS)取日期段, 不调用 date.today()(L51 禁时敏)。
    """
    if not isinstance(steps, list) or not steps:
        return False
    changed = False
    groups = {}
    order = []
    for s in steps:
        if not isinstance(s, dict):
            continue
        d = str(s.get("date") or "")
        c = str(s.get("etf_code") or "")
        if not d or not c:
            continue
        k = (d, c)
        if k not in groups:
            groups[k] = []
            order.append(k)
        groups[k].append(s)
    # 运行日(到期门槛比较基准): 显式注入优先, 否则取 now 的日期段; 全程不调 date.today()(L51)。
    _run_day = str(run_date or "").replace("-", "") or str(now or "")[:10].replace("-", "")
    for k in order:
        rows = groups[k]
        have = {int(s.get("seq") or 0) for s in rows}
        if 1 not in have or all(x in have for x in STANDARD_SEQS):
            continue
        s1 = next((s for s in rows if str(s.get("seq")) == "1"), None)
        if not s1:
            continue
        # 卖出日 = 信号日后第 10 交易日; 老行无 signal_date, 用 buy_date 等价换算(第 9 个 > buy_date)
        sell_date = ""
        if trade_dates:
            sell_date = _nth_trading_day_after(trade_dates, str(s1.get("date") or ""), 9)
        # 算不出卖出日 → 跳过该组(不写 seq5 null, 见函数 docstring P0-3 收口), 历史组不阻断整轮
        if not sell_date:
            log(f"auto_trade_steps 迁移跳过 {s1['etf_code']} {s1.get('etf_name') or ''} "
                f"date={s1['date']}: 交易日历算不出 D+10 卖出日(sell_date 空), 不写 seq5 null")
            continue
        # 到期门槛(#428 收口): 卖出日早于运行日 = 早已到期的旧持仓组, 不补出过期「待执行」卖出行。
        if _run_day and sell_date < _run_day:
            log(f"auto_trade_steps 迁移跳过 {s1['etf_code']} {s1.get('etf_name') or ''} "
                f"date={s1['date']}: 卖出日 {sell_date} 早于运行日 {_run_day}(已到期), 不补过期卖出行")
            continue
        p = {
            "buy_date": s1["date"],
            "etf_code": s1["etf_code"],
            "etf_name": s1.get("etf_name") or "",
            "prev_close": s1.get("order_price"),
            "amount": s1.get("amount") or BUY_AMOUNT,
            "signal": s1.get("signal") or "",
            "track_score": s1.get("track_score"),
        }
        for st in _build_steps_for_plan(p, now, sell_date):
            if int(st["seq"]) in have:
                continue
            # 迁移补行与回填段(#106)同标记: 前端显示「回填」角标, 说明干跑阶段恒 pending 不回写执行状态
            st["backfilled"] = True
            steps.append(st)
            have.add(int(st["seq"]))
            changed = True
            log(f"auto_trade_steps 迁移补齐 seq{st['seq']} {s1['etf_code']} {s1['etf_name']} date={s1['date']}")
    return changed


def _score_eq(a, b) -> bool:
    """track_score 浮点比较(round 到 4 位防浮点误差; None 两端相等)。"""
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    try:
        return round(float(a), 4) == round(float(b), 4)
    except (TypeError, ValueError):
        return str(a) == str(b)


def _idempotency_check(steps, buy_date, new_codes, allow_past_replace=False, new_score_map=None):
    """幂等判定(2026-09-17 升级 buy_date+seq1 → buy_date+seq1+etf_code, 根治「过时快照不自愈」;
    2026-09-18 ⑤ 加已过执行日 replace 冻结 gate; 2026-09-18 缺陷a 加 repair 模式 ts 漂移判定)。

    执行日 buy_date 已有 seq1 挂单行时, 比较其 etf_code 集合与本次重算 top1(new_codes):
      - 一致 → 日常 "skip"(无漂移, 幂等跳过); 一致 且 repair 模式传 new_score_map 时, 额外逐行比较
        seq1 track_score 与本次重算(冻结分口径)——ts 漂移(etf_code 相同但 track_score 被旧排序写成
        非冻结分)也视为漂移 → replace。
      - 不一致 → 漂移; 若 buy_date 已过执行日(<=today)则默认 "skip"(⑤ 禁 replace, 防改写已过执行日行),
        否则原地删该 buy_date 全部旧行, 返回 "replace"(调用方重写)
    无 seq1 行 → "append"(正常追加; 回填段 #106 用它补历史未到期卖出行)。
    返回 (action, removed_count, skip_reason): removed_count 仅在 "replace" 时非 0;
    skip_reason ∈ {"match"(etf_code(及 repair 模式下 track_score)一致, 幂等跳过),
    "gate_past"(漂移但已过执行日, ⑤ 禁 replace), "repair_past"(修复模式替换已过执行日 code 漂移行),
    "repair_ts_past"(修复模式替换已过执行日 ts 漂移行), "drift_replace"(未来执行日 code 自愈替换),
    "drift_ts_replace"(未来执行日 ts 自愈替换)}。

    allow_past_replace=True(--repair-backfill 一次性修复模式): 漂移且已过执行日时仍 replace, 用于把
    commit 2f9502a92(K=1 排序改用信号日冻结分)之前写错的 backfilled 历史行(code 与 ts 两种漂移)重写
    正确。日常运行(False)行为不变: ⑤ gate 仍冻结已过执行日行, 防改写历史组(修复不会天天来回改),
    幂等只比 etf_code(new_score_map 不生效)。

    ⚠ ⑤ 已过执行日 replace 冻结 gate(2026-09-18, 3版本漂移根因③): 只包住 replace 分支——
      - 有 seq1 且漂移 且 buy_date <= today → "skip"(禁止 replace: 9-17 22:30 回填 20260916
        曾 replace 改写 9-17 执行日行; 执行日已过的历史组不再重写; 仅 --repair-backfill 显式豁免)
      - append/skip 分支不受 gate 影响: 无 seq1 的历史组仍 append 补卖出行(#106 正常功能, 不改写
        已存在行, 只补缺失提醒, 无执行风险), 一致组照常 skip。
      主链 buy_date=T+1>today 的漂移自愈不受影响; 迁移 _backfill_missing_seqs(L342-360)不走本函数,
      不受影响; gap_check 改执行状态不走生成器, 不受影响。
    """
    existing_seq1 = [s for s in steps if str(s.get("date")) == buy_date and str(s.get("seq")) == "1"]
    if not existing_seq1:
        return "append", 0, "append"
    existing_codes = {str(s.get("etf_code") or "") for s in existing_seq1}
    _today_str = _today()  # YYYYMMDD
    past = str(buy_date or "") <= _today_str
    if existing_codes == new_codes:
        if allow_past_replace and new_score_map:
            # repair 模式: 逐行核对 seq1 track_score 与本次重算(冻结分口径)一致, 防 ts 漂移漏修。
            for s in existing_seq1:
                _ec = str(s.get("etf_code") or "")
                if _ec in new_score_map and not _score_eq(s.get("track_score"), new_score_map[_ec]):
                    removed = sum(1 for _s in steps if str(_s.get("date")) == buy_date)
                    steps[:] = [x for x in steps if str(x.get("date")) != buy_date]
                    return "replace", removed, "repair_ts_past" if past else "drift_ts_replace"
        return "skip", 0, "match"
    if past and not allow_past_replace:
        # 漂移且已过执行日 → ⑤ gate 禁 replace(默认), 保持历史行不动(--repair-backfill 显式豁免)。
        return "skip", 0, "gate_past"
    # 漂移 → 删旧行重写: 未来执行日自愈(past=False), 或修复模式豁免已过执行日行(past and allow_past_replace)。
    removed = sum(1 for s in steps if str(s.get("date")) == buy_date)
    steps[:] = [s for s in steps if str(s.get("date")) != buy_date]
    return "replace", removed, "repair_past" if past else "drift_replace"


def _norm_signal(sig: str) -> str:
    """买信号归一: buy_special_filtered(邮件链路变体名) -> buy_special(与 queries/前端同口径)。"""
    return "buy_special" if str(sig or "") == "buy_special_filtered" else str(sig or "")


def _top_etf_by_score(etfs):
    """首页 AI建议 top1 判定(static-site/app.js _topEtfByScore 同构):
    _bk_top(冻结表权威)优先; 未命中 → 纯 max(track_score), 平手回退 similarity(与回测 _build_best_etf 同准则)。

    2026-09-18 ③ K=1 赢家随信号日 T 固化: 命中 _bk_top 且带 _bk_ts(冻结分)时返回冻结分副本
    (track_score 覆盖为 _bk_ts), 与前端同构——排序值用冻结时点分, 不随 board_etf_map 双树/重生值漂移。"""
    if not etfs:
        return None
    for _e in etfs:
        if isinstance(_e, dict) and _e.get("_bk_top") is True:
            _bk_ts = _e.get("_bk_ts")
            if isinstance(_bk_ts, (int, float)):
                _fz = dict(_e)
                _fz["track_score"] = _bk_ts
                return _fz
            return _e
    best = None
    for _e in etfs:
        if not isinstance(_e, dict):
            continue
        ts = _e.get("track_score")
        if ts is None:
            continue
        if best is None or ts > best.get("track_score", -1):
            best = _e
        elif ts == best.get("track_score"):
            if (_e.get("similarity") or -1) > (best.get("similarity") or -1):
                best = _e
    return best


def _signal_candidates(conn, cfg, T, freeze, sig_stats):
    """首页 overview 同款构建当日信号候选(signal_daily 注入 etfs + 冻结 _bk_top + ai_macro)。

    返回 sigs, 每条含: date/index_id/signal/reason/etfs/_bt_in_universe/ai_macro/_top1/_rating。
    """
    rows = conn.execute(
        "SELECT date, index_id, signal, reason FROM signal_daily "
        "WHERE date=? AND index_id NOT LIKE 's.%%' ORDER BY index_id",
        (T,),
    ).fetchall()
    capture_sql_rows(conn, "signal_daily", rows, query_scope={"session_date": T, "exclude": "s.*", "columns": ["date", "index_id", "signal", "reason"]})
    capture_event("plan_signal_read", session_date=T, row_count=len(rows))
    from app.fx_contract import filter_signals
    sigs = filter_signals(rows)
    if not sigs:
        return sigs
    _mkt_map = appq._ai_macro_build_market_map(cfg)
    _tier_state, _tier_dates, _ma60_bull_state = appq._ai_macro_build_market_state(conn)
    _cyb_state, _cyb_dates = appq._ai_macro_build_cyb_tier(conn)
    _ctx = {
        "rating_of": lambda _s: appq._ai_macro_rating_of(_s, sig_stats),
        "market_of": lambda _iid: _mkt_map.get(_iid or "", ""),
        "track_score_of": appq._ai_macro_track_score_of,
        "tier_of": lambda _d: appq._ai_macro_tier_at(_d, _tier_state, _tier_dates),
        "ma60_bull_of": lambda _d: appq._ai_macro_ma60_bull_at(_d, _ma60_bull_state, _tier_dates),
        "cyb_tier_of": lambda _d: appq._ai_macro_tier_at(_d, _cyb_state, _cyb_dates),
    }
    # 晚到信号判定(与 overview L1197-1262 同口径): T+1 晚到补入(sz_div/深证红利 9-22 当晚未入库、
    # 9-23 17:50 全量重建才补入)的信号需在固化时剔除 —— 固化快照只收「固化时点已可见」的信号集,
    # 防首页历史日期被晚到数据改写(用户 2026-08-14 口径: 17:50 固化后/21:00 补采才进=迟到)。
    _late_excl_markets = {"global", "hk", "hk_industry"}
    _mkt_cfg = {i["id"]: i.get("market") for i in cfg.get("indices", [])}
    _il_cov = {}
    _ile_first = {}
    try:
        _row = conn.execute(
            "SELECT date, COUNT(*) AS n, MIN(time) AS m FROM signal_intraday_log "
            "WHERE date=? GROUP BY date", (T,),
        ).fetchone()
        if _row:
            _il_cov[T] = (_row["n"], _row["m"])
        for _r in conn.execute(
            "SELECT date, index_id, signal, MIN(time) AS m FROM signal_intraday_log "
            "WHERE date=? AND time <= '17:00' GROUP BY date, index_id, signal", (T,),
        ).fetchall():
            _ile_first[(_r["date"], _r["index_id"], _r["signal"])] = _r["m"]
    except Exception:
        _il_cov, _ile_first = {}, {}
    for _s in sigs:
        # ETF 候选注入(board_etf_map 或 self ETF), 与 overview L1186-1193 同款
        _self = appq._self_etf_for(_s["index_id"], cfg, conn)
        if _self:
            _s["etfs"] = _self["etfs"]
        else:
            _s["etfs"] = [dict(_e) for _e in (appq.etf_for(_s["index_id"]).get("etfs") or [])]
        # 冻结表命中 → 该信号 top1 = 回测标的(标 _bk_top 权威); 空数组指数不从冻结 prepend(同首页)
        appq._align_home_top1_to_backtest(_s, freeze)
        _s["_bt_in_universe"] = any(_e.get("track_score") is not None for _e in (_s.get("etfs") or []))
        # AI宏降亏命中标注(与 overview L1444-1452 同款)
        _f = appq._ai_macro_hit_filters(_s, _ctx)
        _s["ai_macro"] = {"hit": bool(_f), "filters": _f}
        _s["_top1"] = _top_etf_by_score(_s.get("etfs"))
        _s["_rating"] = appq._ai_macro_rating_of(_s, sig_stats)
        # hs300 四档(T 日大盘状态, bullAuxBackupStop a9 分支判定用)
        _s["_tier_at"] = appq._ai_macro_tier_at(T, _tier_state, _tier_dates)
        # 晚到判定(与 overview 同款三条件): 非 global/hk 市场 ∧ 当日盘中无首现 ∧ 当日盘中轮覆盖完整
        _iid = _s["index_id"]
        if _iid.startswith(("g.", "s.")):
            _s["_bt_late"] = False
        elif _mkt_cfg.get(_iid, None) in _late_excl_markets:
            _s["_bt_late"] = False
        else:
            _cov = _il_cov.get(_s["date"])
            _cov_ok = bool(_cov) and _cov[0] >= 3 and (_cov[1] or "24:00") <= "17:00"
            _seen = (_s["date"], _iid, _s["signal"]) in _ile_first
            _s["_bt_late"] = _cov_ok and not _seen
    return sigs


# 权威固化记录索引(日志解析, 2026-09-23 协调者钉):
#   launchd 日志里每次运行主链会打印「K=1 保留信号=['index_id|signal|etf_code ts=xx']」,
#   这就是该信号日 T 固化时点的权威 K=1 记录(22:30 定时固化, 用的是当刻真实 DB)。
#   回填过去 30 天时**优先采信这份日志**, 不要用当前 DB 重演近似——重演修不了「当时在但
#   冻结分晚到」的漂(9-16 例: H30590 当时就在, 只是冻结分 22:02 才追加, 固化时选了 159219
#   恒 深证100ETF; 用当前 DB 重演照样选 H30590→159213, 还原不出固化的 159219。只有日志能还原)。
class _AuthoritativeLogRecord:
    """单条权威固化记录: 信号日 T -> {index_id, signal, etf_code, etf_name, track_score}。
    来源=launchd 日志主链「K=1 保留信号」行(+紧跟的「计划条目」行补齐 etf_name)。"""
    __slots__ = ("index_id", "signal", "etf_code", "etf_name", "track_score")
    def __init__(self, index_id, signal, etf_code, etf_name, track_score):
        self.index_id = index_id
        self.signal = signal
        self.etf_code = etf_code
        self.etf_name = etf_name
        self.track_score = track_score


_LOG_K1_RE = re.compile(
    r"K=1 保留信号=\['([^|]+)\|([^|]+)\|(\d{6})\s+ts=([0-9.]+)'"
    r"(?:,\s*'[^']*')*\]"
)
_LOG_RUN_RE = re.compile(r"T=(\d{8})")
_LOG_PLAN_ITEM_RE = re.compile(r"nextday_plan\]\s+(\d{6})\s+(\S+)\s+prev_close=")
_LOG_BACKFILL_RE = re.compile(r"\[回填\d{8}")


def _load_authoritative_log(log_path=None) -> dict:
    """从 launchd 日志(或路径)解析各信号日的权威固化 K=1 记录。

    规则:
      - 只采信「主链」段的 K=1 保留信号行(行内无 [回填T] 前缀; [回填T] 段是重演近似, 非权威)。
      - 每条记录配「REPO=... T=YYYYMMDD」锚定信号日(主链 T 即当日固化信号日)。
      - 相邻「计划条目」行的 etf_name 补齐本记录(日志顺序: T → 当日计划条目行 → K=1 行)。
        (实际更稳: 计划条目行先到, K=1 行后到; 此处按「段落」聚合, 以 计划条目 行为准补名。)
    返回 { 信号日T: [ _AuthoritativeLogRecord, ... ] }  (同日仅 K=1 一条)。
    日志缺失/无匹配 → 空 dict(调用方回退重演近似, 诚实标注)。
    """
    if log_path is None:
        log_path = REPO / "data" / "logs" / "nextday_plan_launchd.log"
    lp = Path(log_path)
    if not lp.exists():
        return {}
    out = {}
    cur_T = None
    name_map = {}            # etf_code -> etf_name(整段收集, 解析完统一后补; 日志顺序=K=1 行在前、计划条目行在后)
    try:
        for line in lp.read_text(encoding="utf-8", errors="replace").splitlines():
            if _LOG_BACKFILL_RE.search(line):
                continue  # [回填T] 段=重演近似, 非权威, 整段跳过
            m = _LOG_RUN_RE.search(line)
            if m and "REPO=" in line:
                cur_T = m.group(1)
                continue
            pm = _LOG_PLAN_ITEM_RE.search(line)
            if pm:
                name_map[pm.group(1)] = pm.group(2)
                continue
            km = _LOG_K1_RE.search(line)
            if not km or not cur_T:
                continue
            index_id, signal, etf_code, ts_s = km.group(1), km.group(2), km.group(3), km.group(4)
            rec = _AuthoritativeLogRecord(index_id, signal, etf_code, "", float(ts_s))
            # 同日多段(如先 dry-run 后实跑)取后一条(实跑); 同日多条取最后
            out[cur_T] = [rec]
    except Exception as e:
        log(f"⚠ 权威固化日志解析失败({lp}): {e}, 回退重演近似")
        return {}
    # 后补 etf_name(计划条目行常晚于 K=1 行出现)
    for _recs in out.values():
        for _r in _recs:
            if not _r.etf_name and _r.etf_code in name_map:
                _r.etf_name = name_map[_r.etf_code]
    return out


def _ai_fade_hit(sig: dict, members) -> bool:
    """首页 _isAiFadeHit 同款降亏判定: ai_macro.filters ∩ S06 基座成员集; a9 基座补 bullAuxBackupStop。

    members: s06.filters_for_date(T) 的 True 键集合; None = S06 快照缺行 fail-open(放行)。
    """
    if members is None:
        return False
    if sig.get("ai_macro", {}).get("hit"):
        fs = sig.get("ai_macro", {}).get("filters") or []
        if any(_fk in members for _fk in fs):
            return True
    if "bullAuxBackupStop" in members:
        # 前端 _isBullStopHit(app.js L2904)同构: sig∈{buy_aux,buy_backup} × tier=牛市·主升
        # 用 kp._tds_fade_spec_hit(LEGACY_SPECS 同源)判定, 避免内联复制分叉
        if kp._tds_fade_spec_hit("bullAuxBackupStop",
                                 {"sig": str(sig.get("signal") or ""), "tier": str(sig.get("_tier_at") or "")}):
            return True
    return False


def _kelly_sort_key(cand: dict):
    """K=1 排序准则(kelly _position_cap_kept_keys / 首页 _posCapSortedFn 同款):
    track_score DESC → rating(high>mid>low) → signal(buy_backup>buy>buy_aux>buy_special) → buy_date ASC。

    2026-09-18 ③ K=1 赢家随信号日 T 固化: 排序分优先取冻结分(_bk_ts, 随信号日 T 固化),
    未命中冻结无 _bk_ts 则取 track_score(与前端 _topEtfByScore 同构, 防双树/重生值漂移)。"""
    _bk_ts = cand.get("_bk_ts")
    ts = _bk_ts if isinstance(_bk_ts, (int, float)) else cand.get("track_score")
    if ts is None:
        ts = -1.0
    return (-float(ts), _RATING_RANK.get(str(cand.get("_rating") or ""), 3),
            _SIG_RANK.get(str(cand.get("signal") or ""), 9), str(cand.get("buy_date") or ""))


def _build_plan_for_day(conn, cfg, db_path, trade_dates, T, freeze, sig_stats, s06, prefix="", snapshot=None,
                        diag=None, k=None):
    """给定信号日 T 构建当日买入计划(首页 AI建议同一条链; 任意 T 通用, 回填段逐日重演即复用本函数)。

    与主链当日计划同一代码路径(信号候选 → 买信号/宇宙/降亏过滤 → K=1 保留 → prev_close 双校验),
    避免回填另写一份造成「第二份实现」漂移(§5.4⑦)。
    返回 plan 列表(每条含 etf_code/etf_name/prev_close/amount/signal/track_score/signal_date/buy_date;
    空列表=当日无计划)。

    2026-09-24 空计划原因标注: 传 diag(dict)时在函数内回填空计划判定素材
    (buy_signals/not_in_universe/no_top1/fade_cut/blocked/no_next_trading_day), 供主链写 empty_reason
    区分「当日无买入信号 / 有信号但全部未入样 / 无下一交易日」三种空因(用户拍板 2026-09-24)。
    """
    _logp = (lambda m: log(f"{prefix} {m}")) if prefix else log
    _k = K if k is None else int(k)
    sigs = _signal_candidates(conn, cfg, T, freeze, sig_stats)
    _logp(f"T={T} signal_daily 信号(排除 s.*)={len(sigs)}")
    if diag is not None:
        diag.update({"buy_signals": 0, "not_in_universe": 0, "no_top1": 0,
                     "fade_cut": 0, "blocked": 0, "no_next_trading_day": False})

    # 买信号 + 入样宇宙 + 降亏过滤(首页 kept 同款): 先滤降亏再选 top-K
    _f6 = s06.filters_for_date(T)
    members = {k for k, v in (_f6 or {}).items() if v} if _f6 else None
    if members is None:
        _logp(f"⚠ s06 快照缺行(T={T} 无基座), 降亏过滤 fail-open 放行(与前端降级契约一致)")
    kept_signals = []
    fade_cut = []
    for _s in sigs:
        _sig = _norm_signal(_s["signal"])
        if _sig not in BUY_SIGNALS:
            continue
        if diag is not None:
            diag["buy_signals"] += 1
        if not _s.get("_bt_in_universe"):
            if diag is not None:
                diag["not_in_universe"] += 1
            _logp(f"  - {_s['index_id']} {_sig} 未入样宇宙(无跟踪 ETF track_score)")
            continue
        top1 = _s.get("_top1")
        if not top1 or top1.get("track_score") is None:
            if diag is not None:
                diag["no_top1"] += 1
            continue
        if _ai_fade_hit(_s, members):
            fade_cut.append(f"{_s['index_id']} {_s['signal']} ai_filters={_s['ai_macro']['filters']}")
            if diag is not None:
                diag["fade_cut"] += 1
            continue
        kept_signals.append({
            "signal_date": T,
            "index_id": _s["index_id"],
            "signal": _sig,
            "etf_code": str(top1.get("code") or ""),
            "etf_name": str(top1.get("name") or "") or str(top1.get("code") or ""),
            "track_score": top1.get("track_score"),
            "track_tier": top1.get("track_tier"),
            "_rating": _s.get("_rating"),
            # ③ 2026-09-18 冻结分双保险: 命中 _bk_top 时带冻结分, _kelly_sort_key 优先用它排序
            "_bk_ts": top1.get("_bk_ts"),
            # 晚到标记(固化剔除用): T+1 晚到补入的信号不写入历史冻结快照(防首页历史日期被改写)
            "_bt_late": _s.get("_bt_late") is True,
        })
    for _c in fade_cut:
        _logp(f"  ✗ 降亏过滤剔除: {_c}")
    _logp(f"当日买入信号通过降亏候选={len(kept_signals)}")

    # ---- K=1 保留(首页 AI建议 top1 同款排序) ----
    buy_date = _next_trading_day(trade_dates, T)
    if buy_date is None:
        if diag is not None:
            diag["no_next_trading_day"] = True
        _logp(f"⚠ 交易日历无 > {T} 的下一交易日(可能 T 已是日历最后一天), 走空计划")
        kept_signals = []
    for _c in kept_signals:
        _c["buy_date"] = buy_date
    kept_signals.sort(key=_kelly_sort_key)
    # ---- 信号冻结快照固化(2026-09-23 首页历史日期漂移根治) ----
    # 固化时点 = 操作计划生成时刻: 捕获「当日完整入样买信号 top-K 排序结果」(排序后未截断, 含
    # lost 全部候选), 写入快照 days[T] —— 含每个信号的 code/name/track_score/冻结分/对应标的。
    # 历史日期(非 overview.date 当日)前端读快照排序, 不随每天重算漂移(§5.1⑥ 防前视: 固化即定格)。
    # 剔除晚到信号(_bt_late=true): T+1 晚到补入(如 9-22 sz_div 深证红利 9-23 17:50 才入库)当时
    # 固化不可见, 不得写入快照压过当时可见的赢家(9-22 家电 561120 恒在首位)。
    if snapshot is not None and snapshot.get("schema_version"):
        _snap_days = snapshot.setdefault("days", {})
        # 已固化日期不覆盖(固化即定格): 防二次运行时用变化后的 DB 数据改写历史固化结果
        if T not in _snap_days:
            _snap_days[T] = [{
                "index_id": c["index_id"],
                "signal": c["signal"],
                "etf_code": c["etf_code"],
                "etf_name": c["etf_name"],
                "track_score": c["track_score"],
                "rating": c.get("_rating"),
                "bk_ts": c.get("_bk_ts"),
                "late": c.get("_bt_late") is True,
                "source": "replay",  # 重演近似(无权威固化日志记录/当日主链); 权威日志回填置 "log"
            } for c in kept_signals if not c.get("_bt_late")]
            _logp(f"📌 快照固化 {T}: {len(_snap_days[T])} 条排序结果(剔除晚到 "
                  f"{sum(1 for c in kept_signals if c.get('_bt_late'))} 条)")
    if _k > 1:
        # F1(批 6 审查 2026-12-03): K>1 同 ETF 去重。真实冻结表存在「同一 ETF 被多个
        # index|signal 同时选中」的日期(161/4384 日, 例 20261028 512480 被 thsc_301085 与
        # thsc_308700 同时选中)。若不去重, 计划里同一 etf_code 出现两档, trigger 的 K>1
        # supersede(etf_code=? OR k_rank=?)会让后一档顶掉前一档 → 计划 2 档 / 账本 1 条静默不一致。
        # 规则: 已按 _kelly_sort_key 排序, 每个 etf_code 只保留首现档(排序最优), 被去掉的位次
        # 由后续不同标的候选递补, 再截 top-K。
        _deduped, _dup_dropped, _seen_codes = [], [], set()
        for _c in kept_signals:
            _code = str(_c.get("etf_code") or "")
            if _code and _code in _seen_codes:
                _dup_dropped.append(f"{_c['index_id']}|{_c['signal']}|{_code}")
                continue
            _seen_codes.add(_code)
            _deduped.append(_c)
        if _dup_dropped:
            _logp(f"K>1 同 ETF 去重: 丢弃后位档 {_dup_dropped}(同标的只保留排序最优一档, 空位由后续候选递补)")
        kept_signals = _deduped
    kept_signals = kept_signals[:_k]
    _kept_desc = [f"{c['index_id']}|{c['signal']}|{c['etf_code']} ts={c['track_score']}" for c in kept_signals]
    _logp(f"K={_k} 保留信号={_kept_desc}")

    # ---- prev_close + 双校验(原逻辑保留) ----
    plan = []
    for _rank, t in enumerate(kept_signals, start=1):
        etf_code = t["etf_code"]
        etf_name = t["etf_name"]
        track_score = t["track_score"]
        # 信号日收盘 = etf_daily 该 etf T 日 close(挂单价上限 + 伪跳空校验参考点)
        _, prev_close = _prev_close(db_path, etf_code, T)
        sig_close = prev_close
        # 双校验 ①: prev_close>0 非停牌(信号日 T 有成交, 挂单价上限有效)
        if prev_close is None or prev_close <= 0:
            if diag is not None:
                diag["blocked"] += 1
            _logp(f"  ✗ {etf_code} {etf_name} prev_close={prev_close}(非停牌校验失败, 信号日无成交)")
            continue
        # 双校验 ②: 伪跳空剔除真口径(次日 open / 信号日收盘 - 1, |gap|>20% 剔除;
        #            与回测 signal_kelly_backtest.PSEUDO_GAP_EXCLUDE 同式, 防除权/份额折算错位)
        nxt_open = _next_open(db_path, etf_code, T)
        if nxt_open is not None and nxt_open > 0:
            gap = nxt_open / sig_close - 1.0
            if abs(gap) > PSEUDO_GAP:
                if diag is not None:
                    diag["blocked"] += 1
                _logp(f"  ✗ {etf_code} {etf_name} 伪跳空剔除 nxt_open={nxt_open} sig_close={sig_close} gap={gap:.2%}")
                continue
        else:
            # T+1 开盘价未入库(当日计划, 次日未开盘) → 跳过, 留 9:26 nextday_gap_check 二次剔除
            _logp(f"  ~ {etf_code} {etf_name} 次日开盘价未入库(nxt_open={nxt_open}), 留 9:26 gap-check 兜底")
        entry = {
            "etf_code": etf_code,
            "etf_name": etf_name,
            "prev_close": round(prev_close, 4),
            "amount": BUY_AMOUNT,
            "signal": t["signal"],
            "track_score": track_score,
            "signal_date": T,
            "buy_date": buy_date,
        }
        # K>1 才写 k_cap/k_rank:K=1 计划输出逐字保持不变(默认行为冻结)。
        if _k > 1:
            entry["k_cap"] = _k
            entry["k_rank"] = _rank
        plan.append(entry)
    return plan


# ---- 空计划原因标注(2026-09-24 用户拍板: 不配入样宇宙, 但空计划文案要说清原因) ----
_EMPTY_REASON_CN = {
    "no_buy_signal": "当日无任何买入信号, 按规则不出买入计划",
    "not_in_universe": "当日有买入信号但均未进入买入计划(未入样/被过滤/被剔除), 按规则不出买入计划",
    "no_next_trading_day": "当日之后无下一交易日(如假期前/交易日历末端), 按规则不出买入计划",
}


def _infer_empty_reason(diag):
    """空计划原因枚举判定(优先级: 无下一交易日 > 当日无买信号 > 有买信号但全部未入样)。
    仅在 plan 为空时有意义; diag 为空 dict(旧路径未收集)时返回 "" 由调用方回退。"""
    if not diag:
        return ""
    if diag.get("no_next_trading_day"):
        return "no_next_trading_day"
    if not diag.get("buy_signals"):
        return "no_buy_signal"
    return "not_in_universe"


def _build_empty_detail(diag):
    """空计划原因细分(empty_detail): 被挡信号逐类计数, 供前端/邮件人话说明; 无细分返回空串。"""
    if not diag:
        return ""
    parts = []
    if diag.get("not_in_universe"):
        parts.append(f"未入样宇宙(无跟踪 ETF) {diag['not_in_universe']} 个")
    if diag.get("no_top1"):
        parts.append(f"无匹配 top1 标的 {diag['no_top1']} 个")
    if diag.get("fade_cut"):
        parts.append(f"被 AI 降亏过滤剔除 {diag['fade_cut']} 个")
    if diag.get("blocked"):
        parts.append(f"停牌/伪跳空剔除 {diag['blocked']} 个")
    return "；".join(parts) if parts else ""


def _repair_backfill_window(trade_dates, T, steps_doc):
    """repair 模式(--repair-backfill)回填窗口: 常规最近 BACKFILL_WINDOW_DAYS 交易日 + 显式枚举现有
    backfilled 行的 buy_date 反推 signal_date(前一交易日)。

    原因(2026-09-18 缺陷b): 固定 [-BACKFILL_WINDOW_DAYS:] 只覆盖 20260904 起的窗口, 早于窗口的
    signal 20260902(道琼斯 ts 漂移)/20260903(光伏 code 漂移)漏修。显式枚举保证任何历史漂移行
    的 signal_date 都进窗口重演。日常模式窗口保持 [-BACKFILL_WINDOW_DAYS:] 不变。
    """
    days = [d for d in trade_dates if d < T]
    window = set(days[-BACKFILL_WINDOW_DAYS:])
    td_set = set(trade_dates)
    for st in steps_doc.get("steps", []):
        if not st.get("backfilled"):
            continue
        bd = str(st.get("date") or "")
        if bd not in td_set:
            continue
        idx = trade_dates.index(bd)
        if idx > 0:
            window.add(trade_dates[idx - 1])
    return sorted(window)


def _backfill_historical_groups(conn, cfg, db_path, trade_dates, T, freeze, sig_stats, s06,
                                steps_doc, now, repair_backfill=False, snapshot=None, k=None):
    """历史持仓回填段(#106): 最近 BACKFILL_WINDOW_DAYS 交易日窗口内补未到期卖出行。

    对窗口内每个历史信号日 T'(< T 且落在窗口), 用 _build_plan_for_day 重演当日计划,
    把生成的完整行为链(seq1-5)追加到 steps_doc, 每条带 backfilled=true 标记。
    幂等: date(buy_date)+seq1+etf_code(+repair 模式下 track_score)判定(一致跳过, 漂移删旧行重写自愈
    替换), 重复跑不产生重复行。
    只补未到期组(sell_date >= T 且非空): 已到期(sell_date < T)的旧持仓不生成卖出提醒(防过期骚扰)。
    sell_date 算不出(日历截断)时无论日常/repair 模式都跳过该组(不写 seq5 空卖出日, #428 收口)。
    repair_backfill=True(--repair-backfill): 透传 _idempotency_check 豁免 ⑤ gate, 一次性重写已过执行日
    的漂移 backfilled 历史行(commit 2f9502a92 排序改冻结分前写错的行); 窗口扩展为
    _repair_backfill_window(常规窗口 + 枚举现有 backfilled 行 signal_date, 覆盖窗口外历史漂移行);
    并豁免「已到期组跳过」gate(缺陷c: 已到期组的 ts/code 漂移同样要改对, 日常模式保持跳过)。
    返回是否写入了新行。
    """
    if not trade_dates:
        return False
    window = _repair_backfill_window(trade_dates, T, steps_doc) if repair_backfill else \
        [d for d in trade_dates if d < T][-BACKFILL_WINDOW_DAYS:]
    _logp = lambda m: log(f"[回填] {m}")
    changed = False
    for Tb in window:
        plan_b = _build_plan_for_day(conn, cfg, db_path, trade_dates, Tb, freeze, sig_stats, s06,
                                     prefix=f"[回填{Tb}]", snapshot=snapshot, k=k)
        if not plan_b:
            continue
        bd = str(plan_b[0]["buy_date"] or "")
        # 先判到期(与旧口径一致: 已到期组不删只不再补, 防过期骚扰; 漂移自愈只作用于未到期组)。
        # repair 模式豁免(缺陷c 2026-09-18): --repair-backfill 目的就是改写历史漂移行, 已到期组
        # (卖出日 < T)同样有历史漂移, 必须继续走幂等 replace 改对 ts/code; 日常模式保持跳过不变。
        sell_date = _nth_trading_day_after(trade_dates, str(plan_b[0]["signal_date"]), 10) if trade_dates else ""
        # 空卖出日守卫(#428 收口, --repair-backfill 手工模式同样生效): 日历算不出 D+10 卖出日时
        # 一律不写该组(不写 seq5 sell_date 空/None), 只跳过该组继续处理其余组——与主链 fail-fast
        # 整轮非零的区别: 手工修复模式不阻断整轮。下游 nextday_exec 用 `sell_date or date` 回退,
        # 空卖出日会被误判成买入日当卖到期日。
        if not sell_date:
            _logp(f"跳过组 buy_date={bd}: 交易日历算不出 D+10 卖出日(sell_date 空), 不写 seq5 空卖出日")
            continue
        # 已到期组(卖出日 < T)日常模式跳过, 防过期卖出提醒; repair 模式豁免(见 docstring 缺陷c)。
        if sell_date < T and not repair_backfill:
            _logp(f"跳过已到期组 buy_date={bd} sell_date={sell_date}(< T {T})")
            continue
        # 幂等(与主链当日追加同判定, 2026-09-17 升级 buy_date+seq1+etf_code): 已有该执行日 seq1
        # 且 etf_code 一致 → 跳过; 漂移 → 删旧行重写(自愈替换); --repair-backfill 豁免 ⑤ gate 改已过执行日
        # 行 + 升级比较 track_score(缺陷a 2026-09-18), 修 etf_code 相同但 ts 被旧排序写错的漂移。
        _new_codes = {str(p.get("etf_code") or "") for p in plan_b}
        _new_score_map = {str(p.get("etf_code") or ""): p.get("track_score") for p in plan_b}
        _action, _removed, _skip_reason = _idempotency_check(
            steps_doc["steps"], bd, _new_codes, allow_past_replace=repair_backfill,
            new_score_map=_new_score_map if repair_backfill else None)
        if _action == "skip":
            if _skip_reason == "gate_past":
                _logp(f"幂等跳过 buy_date={bd}(漂移但已过执行日, ⑤ gate 禁 replace, 不改写历史)")
            else:
                _logp(f"幂等跳过 buy_date={bd}(已在表且 etf_code/track_score 一致)")
            continue
        if _action == "replace":
            _tag = "修复替换(--repair-backfill)" if _skip_reason in ("repair_past", "repair_ts_past") else "自愈替换"
            _kind = "ts 漂移" if _skip_reason in ("repair_ts_past", "drift_ts_replace") else "etf_code 漂移"
            _logp(f"{_tag} buy_date={bd} 旧行 {_kind}, 删旧行 {_removed} 行重写")
        for p in plan_b:
            for st in _build_steps_for_plan(p, now, sell_date):
                st["backfilled"] = True
                steps_doc["steps"].append(st)
            changed = True
            _logp(f"回填补历史持仓卖出行 {p['etf_code']} {p['etf_name']} buy_date={bd} sell_date={sell_date} backfilled")
    return changed


# ── G12 核验/补传预算常量(2026-12-03 返修 F1; 依据 = 审查报告 F1 + 云上
#    trade-nextday-plan.service TimeoutStartSec=600)──────────────────────────────
# 最坏路径算式(**统一口径, 代码/报告/测试同一套数字**, 审查 F1-note 三处不一致已收敛):
#   上传前开销 ≤10s
#   + 批量上传 ≤480s
#   + 核验/补传/再核验 ≤(540-480-20)=40s(吃 stage deadline, 最后 20s 留作收尾起点)
#   + 等锁诊断 ≤15s(_R2_DIAG_BUDGET_S, 22 把锁逐把 lsof/ps 的最坏 220s 必须夹紧)
#   + 收尾告警 notify ≤35s(_R2_ALERT_TIMEOUT_S, 原默认 60s 也夹紧)
#   ⇒ ≤580s < 600s systemd 硬墙(余 20s)
#   ⇒ 超时路径也能先把「缺失清单 + 告警」写出去, 不会被 SIGKILL 吞掉。
# 旧实现(审查 F1 实测): 补传按「每文件 40s × N」且核验 HEAD 继承云上 R2_UPLOAD_HTTP_TIMEOUT=600,
#   3 个全缺时 120s+ 且单次 HEAD 可耗 600s ⇒ 必越墙。
_R2_BATCH_TIMEOUT_S = 480     # 批量上传子进程上限(原值, 不变)
_R2_STAGE_BUDGET_S = 540      # 进入上传阶段起的总预算(批量+核验+补传+收尾共用)
_R2_STAGE_RESERVE_S = 20      # stage 末尾预留: 核验补传不得占用, 给收尾诊断/告警起算
_R2_CONFIRM_BUDGET_S = 120    # 正常路径核验+补传目标预算(再被 stage deadline 夹紧)
_R2_HEAD_TIMEOUT_S = 8        # 单次 HEAD 短超时(不得继承云上 600s)
_R2_REPAIR_TIMEOUT_S = 40     # 单文件补传子进程上限
_R2_DIAG_BUDGET_S = 15        # 等锁诊断(lock_paths 逐把探测)总上限, 超出显式标「未探测」
_R2_ALERT_TIMEOUT_S = 35      # 收尾告警 notify.py 子进程上限(默认 60 太长, 会越收尾窗口)


def _deadline_left(deadline):
    """距 deadline 还剩几秒; None = 无 deadline(老调用语义)。"""
    if deadline is None:
        return None
    return deadline - time.monotonic()


def _local_md5(path):
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _r2_object_matches(local, status, etag, clen):
    """F3(2026-12-03): 判 R2 对象是否就是本地这份内容。

    · 单 PUT 对象 ETag = 内容 md5(upload_r2.py:935-943), 以它为准 —— 只比大小会把
      「同尺寸但内容陈旧」判成到位(无信号日 nextday_plan 连续两天字节数常常相同)。
    · multipart ETag 形如 `<分片md5>-N`, 不是内容 md5 ⇒ 才退回比大小(与 verify-r2 同口径)。
    """
    if status != 200:
        return False
    try:
        etag_s = (etag or "").strip().strip('"').lower()
        if len(etag_s) == 32 and "-" not in etag_s:
            return _local_md5(local) == etag_s
        return clen is not None and int(clen) == local.stat().st_size
    except (OSError, ValueError):
        return False


def _r2_verify_files(r2_files, deadline=None):
    """逐个核验 data/<file> 在 R2 的对象是否与本地内容一致(ETag/md5, 回退大小)。

    返回 (states, error):
      states = {file: "ok" | "missing"}（内容不一致/HEAD 超时/预算耗尽都算 missing）；
      error  = 无法加载 upload_r2/HEAD 异常时的一句话（非 None ⇒ 整体核验不可用）。
    deadline=None 时按原语义无限额; 传入 time.monotonic() 绝对截止时刻时, 单次 HEAD
    取 min(_R2_HEAD_TIMEOUT_S, 剩余/剩余文件数) 且只尝试 1 次, 保证整段核验在预算内收口。
    边界: 只用于「上传后再确认」，绝不据此删除/覆盖任何对象(核验失败只会触发有界补传或告警)。
    """
    try:
        import upload_r2 as ur  # 延迟导入: 仅核验时加载(模块级需要 R2 环境, 单测可打桩本函数)
    except Exception as e:  # noqa: BLE001
        return {}, f"无法加载 upload_r2 核验: {type(e).__name__}: {e}"
    data_dir = REPO / "static-site" / "data"
    states = {}
    total = len(r2_files)
    for idx, f in enumerate(r2_files):
        left = _deadline_left(deadline)
        if left is not None and left <= 0.5:
            states[f] = "missing"  # 总预算耗尽未核验: 按缺失处理(补传方向安全, 绝不假绿)
            continue
        local = data_dir / f
        if not local.is_file():
            states[f] = "missing"  # 本地都缺 = 无可上传对象, 不能算到位
            continue
        per_timeout = _R2_HEAD_TIMEOUT_S
        if left is not None:
            per_timeout = max(0.5, min(_R2_HEAD_TIMEOUT_S, left / max(1, total - idx)))
        try:
            status, etag, clen = ur.s3_head(f"data/{f}", bucket=ur.BUCKET, with_len=True,
                                            timeout=per_timeout, attempts=1)
        except TypeError:
            # 兼容旧版 upload_r2(云上可能尚未同步新签名): 退回大小核验, 不让整段核验失效。
            # 已知局限: 此时 HEAD 会继承环境超时, 属过渡态, 下次部署即消失。
            try:
                status, etag, clen = ur.s3_head(f"data/{f}", bucket=ur.BUCKET, with_len=True)
            except Exception:  # noqa: BLE001 - 单个 HEAD 异常按缺失处理(补传幂等, 代价可控)
                states[f] = "missing"
                continue
        except Exception:  # noqa: BLE001
            states[f] = "missing"
            continue
        states[f] = "ok" if _r2_object_matches(local, status, etag, clen) else "missing"
    return states, None


def _r2_repair_missing(missing, T, budget_s, log, deadline=None):
    """对缺失文件逐个走 upload-data-files 单文件小载荷通道补传(有界一次)。

    返回仍缺失的文件列表。deadline 传入时按剩余时间分配: 每个子进程 timeout 取
    min(_R2_REPAIR_TIMEOUT_S, 剩余-1s); 剩余 ≤2s 即停, 未补的直接计入缺失清单 ——
    整段补传绝不超过 deadline(旧实现按「每文件 40s」会 3×40=120s 越墙)。
    """
    still = []
    for f in missing:
        left = _deadline_left(deadline)
        if left is not None and left <= 2:
            log(f"⚠ R2 补传预算耗尽, 跳过 {f}(计入缺失清单)")
            still.append(f)
            continue
        cap = _R2_REPAIR_TIMEOUT_S if left is None else max(1, min(_R2_REPAIR_TIMEOUT_S, int(left - 1)))
        per_file_timeout = max(1, min(cap, max(1, int(budget_s))))
        env = dict(os.environ)
        env.setdefault("REPO", str(REPO))
        env["R2_UPLOAD_LOCK_DOMAIN"] = "data"
        env["R2_UPLOAD_LOCK_TIMEOUT"] = str(max(5, min(30, per_file_timeout // 2)))
        cmd = [PY, str(SCRIPT_DIR / "upload_r2.py"), "upload-data-files", f]
        try:
            log(f"R2 补传(单文件, 有界): {f} timeout={per_file_timeout}s")
            r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=per_file_timeout)
            log(f"R2 补传 {f} 退出码={r.returncode} out={(r.stdout or '').strip()[-300:]}")
            if r.returncode != 0:
                still.append(f)
        except Exception as e:  # noqa: BLE001 - 补传异常不逃逸, 交最终缺失清单告警
            log(f"⚠ R2 补传 {f} 异常: {type(e).__name__}: {e}")
            still.append(f)
    return still


def _r2_confirm_after_upload(r2_files, T, log, *, initial_rc, budget_s=120, deadline=None):
    """上传后核验 → 缺失则一次有界补传 → 再核验。

    budget_s/deadline 是**整段**(核验+补传+再核验)总预算, 不再是「每个文件」预算:
    deadline=None ⇒ deadline = now + budget_s; 调用方也可直接给绝对截止时刻。
    返回 (rc, detail):
      rc=0: 全部到位(含补传后到位)；
      rc=1: 仍有缺失(或核验不可用且 initial_rc!=0)；
      detail: 给日志/告警的说明(含缺失文件清单)。
    """
    if deadline is None:
        deadline = time.monotonic() + max(1, int(budget_s))
    left0 = max(0, int(_deadline_left(deadline) or 0))
    states, err = _r2_verify_files(r2_files, deadline=deadline)
    if err:
        return (0 if initial_rc == 0 else 1), f"核验不可用({err}); 按上传退出码判 rc={initial_rc}"
    missing = [f for f, s in states.items() if s != "ok"]
    if not missing:
        return 0, f"{len(r2_files)}/{len(r2_files)} 已核验到位"
    log(f"⚠ R2 核验缺失 {len(missing)}/{len(r2_files)}: {missing}; "
        f"尝试一次有界补传(整段预算 {left0}s)")
    still = _r2_repair_missing(missing, T, budget_s, log, deadline=deadline)
    states2, err2 = _r2_verify_files(r2_files, deadline=deadline)
    if err2:
        return 1, f"补传后核验不可用({err2}); 缺失清单={still}"
    still2 = [f for f, s in states2.items() if s != "ok"]
    if not still2:
        return 0, f"{len(r2_files)}/{len(r2_files)} 已到位(含补传 {len(missing)} 个)"
    return 1, f"补传后仍缺失 {still2}"


def _uphold_plan_r2_upload(r2_files, T):
    """把次日计划相关文件传 R2(upload-data-files); 返回 r2_rc(0=成功, 1=失败或超时)。

    G12(2026-12-03): 2026-12-02 事故形态是「批量上传 rc=1, 但 3 个文件里 2 个已在 R2」,
    旧实现 rc!=0(含等锁 480s 超时被 kill)一律当失败 ⇒ 线上 nextday_plan 陈旧且误报。
    现口径: **上传结果以 R2 实际对象为准** —— 上传后逐个 HEAD 核验「ETag(单 PUT=内容 md5)」
    是否与本地一致, 缺失文件走 upload-data-files 单文件小载荷通道补传一次, 再核验;
    3/3 到位即 rc=0, 确有缺失才告警非 0 并把缺失清单写进告警正文。核验不可用时退回按上传
    退出码判(不假绿)。

    F1 返修(2026-12-03 审查): 整套「批量上传 + 核验 + 补传 + 收尾」共用一个 stage deadline
    (_R2_STAGE_BUDGET_S=540s), HEAD 用 _R2_HEAD_TIMEOUT_S 短超时 + 单次尝试, 补传按剩余
    时间分配 —— 最坏路径(3 个全缺 + HEAD 极慢)也不会越过 systemd 600s 硬墙, 保证先把
    「缺失清单 + 告警」写出去, 不被 SIGKILL 吞掉。

    C 方案(2026-10-23): 480s 超时的真实原因多半是「排队等锁」而不是「上传慢」, 子进程 stderr
    每 30s 一行等锁心跳被 capture_output=True 吞掉 ⇒ 这里把尾段 + 只读 lsof 查到的持锁进程 +
    说人话文案一起落到日志与告警(字段口径/依据见 docs/ops/r2-lock-plan-20261023.md §4)。

    ⚠ 诊断整段**自带兜底**(2026-10-23 审查阻断项 B1): except handler 里抛出的异常不会被同一个
    try 后面的 except 兜住, 会一路逃到 main() 顶层兜底 ⇒ 后面的「明日计划」通知整段被跳过。
    故: ①诊断调用包内层 try/except, 失败回落成简单告警(保证至少发一条); ②r2_rc=1 的赋值放在
    内层 try/except **之外**, 任何诊断异常都跳不过它。超时值(480)与整体控制流未变。
    """
    # 2026-10-28 分域+梯度: 顶层 data/*.json 域; 锁等待 320s < 本层 subprocess timeout 480s。
    # 2026-12-03 F1: 进入上传阶段即起 stage deadline, 批量上传/核验/补传/收尾全部吃它。
    stage_deadline = time.monotonic() + _R2_STAGE_BUDGET_S
    env = dict(os.environ)
    env.setdefault("REPO", str(REPO))
    env["R2_UPLOAD_LOCK_DOMAIN"] = "data"
    env["R2_UPLOAD_LOCK_TIMEOUT"] = "320"
    cmd = [PY, str(SCRIPT_DIR / "upload_r2.py"), "upload-data-files"] + list(r2_files)
    log("R2: " + " ".join(cmd))
    try:
        # #223②(2026-10-07 用户拍板): 本层 timeout 300 → 480(把慢传带纳入忍耐)。
        # 算式(逐字见 docs/ops/223-123-inner-timeout-evidence-20261006.md §3.3):
        #   480 + 28(上传前 ≤10s + 超时后处理实测 18s) = 508 < 600(本链外层 systemd
        #   TimeoutStartSec 硬墙), 余 92s; 480 亦 > 观测触发的下界 300s(2026-09-30 318s 事件)。
        # 不加运行时梯度守卫(对齐 #6.5 少写抽象: 无第二真实使用者不造抽象):
        #   · #217② 版(无外层感知)照抄会越墙、不可用 —— 其「内层 HTTP(云上 .env=600)≥ 本层
        #     则抬到 内层+300」规则会把 480 抬到 900 > 600(越 systemd 墙, 禁止);
        #   · #223④ overfit 版(有外层感知)在本处行为中性但产噪 —— 代入 外层 600 + 内层 HTTP 600,
        #     走其「外层优先不越墙」分支保持 480(不抬过 600), 但该倒置条件恒真 ⇒ 每次运行打一行永久 warn。
        # 外层固定 600 ⇒ 480 < 600 无倒置, 改由本注释 +
        # tests/test_223_nextday_plan_timeout.py 固化「480 < 600」不变量。
        # 仍 < 内层 HTTP 600 的倒置经拍板接受(外层优先不越墙, 保本层优雅超时先于 systemd SIGKILL)。
        _batch_timeout = max(1, min(_R2_BATCH_TIMEOUT_S,
                                    int(stage_deadline - time.monotonic())))
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=_batch_timeout)
        log(f"R2 退出码={r.returncode}\n{r.stdout}")
        # G12(2026-12-03): 不再「退出码非 0 = 失败」一票判死。upload-data-files 中途单个文件失败
        # 会让整批 rc=1, 但 12-02 事故形态是「前 2 个已在 R2、第 3 个缺失」——先逐个核验真实到位
        # 情况, 缺的走单文件小载荷通道补传一次(有界), 3/3 到位即 rc=0; 确有缺失才告警非 0。
        confirm_rc, detail = _r2_confirm_after_upload(
            r2_files, T, log, initial_rc=r.returncode, deadline=min(
                time.monotonic() + _R2_CONFIRM_BUDGET_S,
                stage_deadline - _R2_STAGE_RESERVE_S,
            ))
        if confirm_rc == 0:
            log(f"R2 核验通过: {detail}")
            if r.returncode != 0:
                log("R2 注: 首次批量上传 rc 非 0, 但核验/补传已确认全部到位(不按失败处理)")
            return 0
        _err = r.stderr[-2000:]
        log(f"⚠ R2 上传失败(核验后仍缺失, 将告警): {detail}; stderr={_err}")
        _severe_alert(
            f"[告警] 次日买入计划 R2 上传失败 rc={r.returncode} {T}",
            f"nextday_plan_generator.py: R2 upload-data-files 退出码 {r.returncode}, "
            f"补传后核验仍缺失: {detail}。"
            f"次日买入计划本地已落盘但 R2 未同步(线上 sss/s 备站可能滞后)。"
            f"<br>R2 stderr: <pre>{_err}</pre>"
            f"<br>日志: {REPO}/data/logs/nextday_plan_launchd.log",
            timeout=_R2_ALERT_TIMEOUT_S,
        )
        return 1
    except subprocess.TimeoutExpired as e:
        r2_rc = 1  # 内层诊断 try/except 之外: 诊断抛任何异常都不会跳过这个赋值
        # G12(2026-12-03): 超时不再「静默截断 → 直接判失败」。被 kill 的批次很可能前几个文件
        # 已落到 R2(12-02 形态: 2/3 成功、第 3 个缺失) ⇒ 先核验真实到位, 缺的一次有界补传;
        # 3/3 到位即 rc=0(超时事实仍写日志), 确有缺失才走等锁诊断 + 告警并把缺失清单写进正文。
        # F1 预算: 核验+补传+再核验共用 stage deadline(批量超时后通常只剩 ~40s),
        # 收尾诊断 ≤15s + 告警 ≤35s ⇒ 上传前 10 + 480 + 40 + 15 + 35 = 580 < 600, 告警必先发出。
        try:
            _confirm_rc, _confirm_detail = _r2_confirm_after_upload(
                r2_files, T, log, initial_rc=1,
                deadline=stage_deadline - _R2_STAGE_RESERVE_S)
        except Exception as _confirm_err:  # noqa: BLE001 - 核验自身异常不得跳过后续告警
            _confirm_rc, _confirm_detail = 1, f"核验/补传异常: {type(_confirm_err).__name__}: {_confirm_err}"
        if _confirm_rc == 0:
            log(f"R2 超时但核验确认全部到位: {_confirm_detail}(不告警不失败; 等锁问题由耗时监控观察)")
            return 0
        log(f"⚠ R2 超时且核验后仍缺失: {_confirm_detail}")
        try:
            # F1 复审残余: 22 把锁 × (lsof 5s + ps 5s) 最坏 220s, 必须夹到 _R2_DIAG_BUDGET_S;
            # 预算耗尽由 probe_locks 显式标「未探测」, 不静默漏。告警子进程另限 35s。
            _diag_deadline = time.monotonic() + _R2_DIAG_BUDGET_S
            _diag_log, _diag_subject, _diag_body = build_lock_timeout_diag(
                e,
                lock_path=os.environ.get("R2_UPLOAD_LOCK", "/tmp/trade_r2_upload.lock"),
                lock_paths=lock_paths_from_env(include_domains=True),   # 全局锁+小锁+20 把域锁逐把探测
                log_path=REPO / "data" / "logs" / "nextday_plan_launchd.log",
                date_tag=T,
                subject_prefix="[告警] 次日买入计划 R2",
                source="nextday_plan_generator.py",
                file_names=r2_files,
                deadline=_diag_deadline,
            )
            log(_diag_log)
            _severe_alert(_diag_subject, f"{_diag_body}<br>核验缺失: {_confirm_detail}",
                          timeout=_R2_ALERT_TIMEOUT_S)
        except Exception as _diag_err:  # noqa: BLE001
            # 诊断本身挂了也必须告警: 回落成原来那句简单告警(保证「至少一条」), 并按原控制流继续。
            log(f"⚠ 等锁诊断失败({type(_diag_err).__name__}: {_diag_err}), 回落简单告警")
            _severe_alert(
                f"[告警] 次日买入计划 R2 上传超时 {T}",
                f"nextday_plan_generator.py: R2 upload-data-files 超时({getattr(e, 'timeout', '?')}s), "
                f"次日买入计划本地已落盘但 R2 未同步(线上 sss/s 备站可能滞后)。"
                f"等锁诊断不可用: {type(_diag_err).__name__}: {_diag_err}。"
                f"<br>核验缺失: {_confirm_detail}"
                f"<br>日志: {REPO}/data/logs/nextday_plan_launchd.log",
                timeout=_R2_ALERT_TIMEOUT_S,
            )
        return r2_rc
    except Exception as e:
        log(f"⚠ R2 上传异常: {e}")
        _severe_alert(
            f"[告警] 次日买入计划 R2 上传异常 {T}",
            f"nextday_plan_generator.py: R2 上传异常 {type(e).__name__}: {e}。<br>日志: "
            f"{REPO}/data/logs/nextday_plan_launchd.log",
            timeout=_R2_ALERT_TIMEOUT_S,
        )
        return 1


from ops_legacy_events import tracked_operation


@evidence_stage(data_root=lambda: REPO, stage="plan",
                chain_id="market_signal_freeze_plan", object_id="nextday_plan", exit_status=True)
@tracked_operation("nextday_plan", repo=lambda: REPO)
def main():
    ap = argparse.ArgumentParser(description="次日买入计划生成器(PRD 阶段一 §3/§6, 干跑)")
    ap.add_argument("--date", default=None, help="信号日 T(YYYYMMDD, 缺省=今天)")
    ap.add_argument("--dry-run", action="store_true", help="只计算打印, 不落盘两树/不 R2/不通知")
    ap.add_argument("--no-r2", action="store_true", help="落盘但不传 R2(自测用)")
    ap.add_argument("--no-notify", action="store_true", help="落盘但不通知(自测用)")
    ap.add_argument("--no-backfill", action="store_true", help="关闭历史持仓回填段(自测/临时关)")
    ap.add_argument("--repair-backfill", action="store_true",
                    help="一次性修复模式: 豁免 _idempotency_check ⑤ gate, 允许 replace 已过执行日的漂移 "
                         "backfilled 历史行(commit 2f9502a92 改信号日冻结分前写错的行; 日常勿用)")
    ap.add_argument("--k", type=int, default=K,
                    help=f"每日保留标的数(默认 {K};K>1 为实验档,计划输出多项并带 k_cap/k_rank,"
                         "云上默认仍 K=1)")
    ap.add_argument("--allow-experimental", action="store_true",
                    help="确认运行 K>1 实验档: 非 --dry-run 的 K>1 会真实落盘两树/R2/通知,"
                         "必须显式加此开关(防误发布)")
    args = ap.parse_args()
    if args.k < 1:
        ap.error(f"--k 必须是 >=1 的整数,收到 {args.k}")
    if args.k > 1 and not args.dry_run and not args.allow_experimental:
        # 批 6 审查低分项(实验闸): K>1 非 dry-run 会走正常发布路径(data/两树 static-site/
        # R2/通知), 云上账本 timer 会消费; 防误发布必须显式 --allow-experimental。
        ap.error("--k>1 为实验档: 非 --dry-run 会真实落盘两树 static-site、上传 R2 并发送通知,"
                 " 需显式加 --allow-experimental 确认后再跑")

    T = args.date or _today()
    capture_identity(session_date=T)
    capture_event("plan_started", dry_run=args.dry_run)
    data_dir = REPO / "static-site" / "data"
    db_path = REPO / "data" / "etf_national_team.db"
    if not db_path.exists():
        db_path = ROOT / "data" / "etf_national_team.db"
    sent_db = REPO / "data" / "sentiment.db"
    if not sent_db.exists():
        sent_db = ROOT / "data" / "sentiment.db"
    log(f"REPO={REPO} T={T} dry_run={args.dry_run}")

    # 输入产物
    s06_doc = _load_json("kelly_mode_s06_state.json", data_dir)
    freeze = capture_loaded("signal_kelly_etf_freeze", appq._etf_freeze())

    # etf_daily 基础就绪检查(全空无法取 prev_close 与交易日)
    etf_dates = _etf_daily_dates(db_path)
    if not etf_dates:
        log("✗ etf_daily 为空, 无法确定 prev_close 与交易日")
        return 2
    # s06 解析器(fail-open: 快照缺行 → None → 降亏放行, 同前端降级契约; 成员集计算在 _build_plan_for_day 内按 T 求)
    s06 = kp.S06Resolver(s06_doc)

    # 交易日集合(权威交易日历优先; 回填窗口与 buy_date 推算共用)
    cal_dates = _trade_calendar_dates(db_path)
    trade_dates = cal_dates or etf_dates
    if not trade_dates:
        log("✗ 交易日历与 etf_daily 均为空, 无法确定下一交易日")
        return 2

    # ---- 信号候选 → 当日计划(复用 _build_plan_for_day, 回填段同一代码路径) ----
    conn = sqlite3.connect(f"file:{sent_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        cfg = capture_loaded("indicators_config", load_config(), config=True)
        sig_stats = capture_loaded("signal_stats", appq.sigstats.load())
    except Exception as e:
        conn.close()
        log(f"✗ 信号统计/配置加载失败: {e}")
        return 2
    # 信号冻结快照加载(覆盖首页近30交易日; 固化时点定格, 已固化日期不覆盖)
    snapshot = {"schema_version": 1, "days": {}}
    for _sp in (data_dir / SNAPSHOT_FILE, GIT_REPO / "static-site" / "data" / SNAPSHOT_FILE,
                ROOT / "data" / SNAPSHOT_FILE):
        if _sp.exists():
            try:
                with _sp.open("r", encoding="utf-8") as _f:
                    _sd = capture_loaded("day_snapshot_and_steps", json.load(_f), resolved_path=str(_sp.absolute()))
                if isinstance(_sd, dict) and isinstance(_sd.get("days"), dict):
                    snapshot = _sd
                    log(f"快照已加载 {len(snapshot['days'])} 日(源 {_sp})")
                    break
            except Exception as _e:
                log(f"⚠ 快照加载失败({_sp}): {_e}, 重建空快照")
    # 首次/缺口回填: 覆盖首页近 SNAPSHOT_DAYS 交易日(含 T)。复用 _build_plan_for_day 固化
    # (同一条链, 不含第二份实现); 仅取快照副作用, 返回 plan 忽略。已固化日期 _build_plan_for_day
    # 内「T not in days」guard 跳过 → 固化即定格, 不覆盖。
    # ⭐ 协调者钉(2026-09-23): 有权威固化记录的日子优先采信 launchd 日志主链「K=1 保留信号」
    #   (固化时点快照, 22:30 当刻真实 DB 选择), 不要用当前 DB 重演近似——重演修不了「当时在但
    #   冻结分晚到」的漂(9-16 例: 固化选 159219, 当前 DB 重演选 H30590→159213, 只有日志能还原)。
    #   auto_trade_steps 也可能被重算改写(9-16 buy_date=20260917 记录的就是漂移后的 159213)。
    #   没有权威记录的更早日期才用重演近似, 诚实标注 source=replay(§23.15 完整版, 无降级展示项)。
    _auth_log = _load_authoritative_log()
    _win = [d for d in trade_dates if d <= T][-SNAPSHOT_DAYS:]
    _auth_used, _replay_used = 0, 0
    for _Tb in _win:
        if _Tb in snapshot.get("days", {}):
            continue  # 已固化(首次已有 / 上次 run 写入)不覆盖
        _auth_recs = _auth_log.get(_Tb)
        if _auth_recs:  # 权威日志记录 → 直接采信固化(非重演), 写成快照 days[T]
            snapshot.setdefault("days", {})[_Tb] = [{
                "index_id": r.index_id,
                "signal": r.signal,
                "etf_code": r.etf_code,
                "etf_name": r.etf_name or "",
                "track_score": r.track_score,
                "rating": None,
                "bk_ts": None,
                "late": False,
                "source": "log",  # 权威固化日志, 非重演
            } for r in _auth_recs]
            _auth_used += 1
            _logp = (lambda m: log(f"[快照{_Tb}] {m}"))
            _logp(f"📌 快照固化 {_Tb}: 采信 launchd 权威固化记录 {len(_auth_recs)} 条(非重演, 源=日志)")
            continue
        # 无权威记录 → 复用 _build_plan_for_day 重演近似(与主链同一条链)
        _build_plan_for_day(conn, cfg, db_path, trade_dates, _Tb, freeze, sig_stats, s06,
                            prefix=f"[快照{_Tb}]", snapshot=snapshot, k=args.k)
        _replay_used += 1
    log(f"信号快照固化完成: {len(snapshot.get('days', {}))} 日(窗口最近 {SNAPSHOT_DAYS} 交易日; "
        f"权威日志 {_auth_used} 日 / 重演近似 {_replay_used} 日 / 已固化跳过 {len(_win) - _auth_used - _replay_used} 日)")

    _diag = {}
    plan = _build_plan_for_day(conn, cfg, db_path, trade_dates, T, freeze, sig_stats, s06,
                               snapshot=snapshot, diag=_diag, k=args.k)

    # ---- 数据就绪 gate(§23.15 不上残缺版): 计划内每只 ETF 的 etf_daily 最新日必须 == T。
    #      #38 根治: 原 gate 用全局 max date(任一 ETF 到 T 就放行), 计划内停在旧日的 ETF(如 159880
    #      停在 09-14)被纳入 → prev_close 非 T 日收盘失真。改为逐只校验计划内 etf_code 最新日。
    #      时序倒挂根治(2026-09-17): fail-closed —— 缺当日收盘价(最新日 < T)时阻塞 + 告警,
    #      不再提供 NEXTDAY_PLAN_FORCE=1 强制继续用前日价(fail-open 已移除)。
    stale_codes = _plan_stale_codes(db_path, plan, T)
    if stale_codes:
        _severe_alert(
            f"[告警] 次日买入计划数据未就绪(缺当日收盘价) {T}",
            f"nextday_plan_generator.py: 计划内 ETF 最新交易日 < T {T}(etf_daily 当日收盘价未入库), "
            f"_prev_close 会退化为前日价(次日买入价时序倒挂), 已阻塞不产出计划。"
            f"<br>stale_codes: {stale_codes}<br>日志: {REPO}/data/logs/nextday_plan_launchd.log",
        )
        log(f"✗ 数据未就绪: 计划内 ETF 停在旧日(最新日 < T {T}, 缺当日收盘价): {stale_codes} "
            f"(etf_daily 当日收盘价未入库, 次日买入价会时序倒挂), 不产出误导性计划(fail-closed)")
        return 2

    # ---- 卖出日 fail-fast(P0-3, 2026-12-23 事故根治): 计划非空时, 每条都必须能算出 D+10 卖出日
    #      (信号日后第 10 个交易日)。事故态: 交易日历截断在 20261231(#415 修复前 2027 日历未补齐),
    #      _nth_trading_day_after 返回 None, 旧实现 sell_date 置空仍照写 auto_trade_steps
    #      (seq5 "sell_date": null / "第 10 个交易日(None)")并 22:31 发出「明日买入计划」;
    #      15 分钟后 sim_trade_trigger 因同一原因 SystemExit 且无业务告警。
    #      根治: 计划不可执行就 fail-closed —— 不落计划/行为链、不发计划通知、退出码非 0,
    #      交 nextday_plan.sh(rc≠0 → ops_legacy_events fail → notify critical)在 22:30 明确报警。
    sell_dates = _plan_sell_dates(trade_dates, plan)
    _missing_sell = [str(p.get("etf_code") or "") for p, sd in zip(plan, sell_dates) if not sd]
    if _missing_sell:
        # --dry-run / --no-notify = 显式「只计算/自测不通知」契约, 不外发 severe(生产 22:30 正常入口
        # 不带这两个开关, 告警照发); 退出码仍非 0, 让自测/包装层都能感知不可执行。
        if not (args.dry_run or args.no_notify):
            _severe_alert(
                f"[告警] 次日买入计划无法确定 D+10 卖出日 {T}",
                f"nextday_plan_generator.py: 计划内 ETF 无法从交易日历算出「信号日后第 10 个交易日」"
                f"(卖出日): {_missing_sell}。<br>交易日历最新日={trade_dates[-1] if trade_dates else '(空)'}, "
                f"信号日 T={T} —— 日历可能被截断(未来交易日缺失)。"
                f"<br>已阻塞: 不产出计划/行为链(auto_trade_steps), 不发「明日买入计划」, 退出码非 0;"
                f"防 22:45 仿真执行因 sell_date 空静默失败。"
                f"<br>日志: {REPO}/data/logs/nextday_plan_launchd.log",
            )
        log(f"✗ 计划内 ETF 无法算出 D+10 卖出日: {_missing_sell} "
            f"(交易日历最新日={trade_dates[-1] if trade_dates else '(空)'}, T={T}), "
            f"不产出计划/行为链、不发计划通知(fail-closed, 退出码 3)")
        return 3

    buy_date = plan[0]["buy_date"] if plan else (_next_trading_day(trade_dates, T) if trade_dates else "")
    # 2026-09-24 空计划日误判根因修复: 产物写交易日历元信息(today/is_trading_day/next_trading_day)。
    # 空计划文档(empty:true, 无 plan)此前前端只能靠内容反推交易日序列, 该日被吞; 现显式写元信息,
    # 前端优先读它, 不依赖内容反推。空/非空都写(§22 一致性); 老前端读到新字段忽略不崩, 新前端读旧产物无字段回退旧逻辑。
    plan_doc = {
        "date": T,
        "today": T,
        "is_trading_day": T in set(trade_dates),
        "next_trading_day": _next_trading_day(trade_dates, T),
    }
    if plan:
        plan_doc["plan"] = plan
    else:
        plan_doc["empty"] = True
        # 2026-09-24 空计划原因标注(用户拍板): 后端给出真实原因, 前端/邮件读它展示, 不许硬编码猜一句。
        _reason = _infer_empty_reason(_diag)
        if _reason:
            plan_doc["empty_reason"] = _reason
            _detail = _build_empty_detail(_diag)
            if _detail:
                plan_doc["empty_detail"] = _detail
        log(f"空计划原因: empty_reason={_reason or '(未收集)'} empty_detail={plan_doc.get('empty_detail') or '(无)'}")
    log(f"计划条目={len(plan)} buy_date={buy_date} is_trading_day={plan_doc['is_trading_day']} "
        f"next_trading_day={plan_doc['next_trading_day']}")
    for p in plan:
        log(f"  {p['etf_code']} {p['etf_name']} prev_close={p['prev_close']} amount={p['amount']} "
            f"signal={p['signal']} track_score={p['track_score']} buy_date={p['buy_date']}")

    # ---- auto_trade_steps.json 处理(加载 → 当日计划追加 → 历史回填 → 迁移; 全内存计算后统一落盘) ----
    steps_doc = {"schema_version": "v1", "steps": []}
    steps_paths = [data_dir / "auto_trade_steps.json", GIT_REPO / "static-site" / "data" / "auto_trade_steps.json"]
    _existing_step_docs: list = []
    for sp in steps_paths:
        if sp.exists():
            try:
                with sp.open("r", encoding="utf-8") as f:
                    existing = capture_loaded("day_snapshot_and_steps", json.load(f))
                if isinstance(existing, dict):
                    _existing_step_docs.append(existing)
                    if not steps_doc["steps"] and isinstance(existing.get("steps"), list):
                        steps_doc["steps"] = existing["steps"]
            except Exception:
                pass
    # F5: executor 往 doc.events 追加审计事件(append-only);生成器落盘只重建 steps 会把它抹掉。
    # 这里把两树既有文档的非 steps 顶层键(至少 events,按事件键去重)合并回来,只追加不覆盖。
    merge_doc_extras(steps_doc, _existing_step_docs)
    # 幂等(2026-09-17 升级 buy_date+seq1 → buy_date+seq1+etf_code, 根治过时快照不自愈):
    # 执行日 buy_date 已有 seq1 且 etf_code 与本次重算 top1 一致 → 跳过; 漂移 → 删旧行重写。
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    steps_changed = False
    if plan:
        _new_codes = {str(p.get("etf_code") or "") for p in plan}
        _new_score_map = {str(p.get("etf_code") or ""): p.get("track_score") for p in plan}
        _action, _removed, _skip_reason = _idempotency_check(
            steps_doc["steps"], buy_date, _new_codes, allow_past_replace=args.repair_backfill,
            new_score_map=_new_score_map if args.repair_backfill else None)
        if _action == "skip":
            if _skip_reason == "gate_past":
                log(f"auto_trade_steps 漂移但已过执行日 date={buy_date}, ⑤ gate 禁 replace, 幂等跳过(不改写历史)")
            else:
                log(f"auto_trade_steps 已含执行日 date={buy_date} 且 etf_code/track_score 一致, 幂等跳过追加")
        else:
            if _action == "replace":
                _repair_tag = "修复替换(--repair-backfill)" if _skip_reason in ("repair_past", "repair_ts_past") else "自愈替换"
                _kind = "ts 漂移" if _skip_reason in ("repair_ts_past", "drift_ts_replace") else "etf_code 漂移"
                log(f"auto_trade_steps {_repair_tag}: 执行日 date={buy_date} 旧行 {_kind} 与本次重算 "
                    f"top1 {sorted(_new_codes)} 漂移, 删旧行 {_removed} 行重写")
            for p, sell_date in zip(plan, sell_dates):
                # 卖出日 = 信号日后第 10 交易日(A 模式 hold_days=10, 与回测 sell_date 口径一致);
                # 上方 fail-fast 已保证非空, 到这里必有值(不再有 sell_date="" 照写行为链的路径)
                for st in _build_steps_for_plan(p, now, sell_date):
                    steps_doc["steps"].append(st)
                steps_changed = True
                log(f"auto_trade_steps 追加完整行为链 {p['etf_code']} {p['etf_name']} "
                    f"buy_date={p['buy_date']} sell_date={sell_date} seq1/2/3/5")

    # 历史持仓回填段(#106): 窗口内每个历史交易日 T' 重演当日计划, 补未到期卖出行(幂等并入同一判定)
    if not args.no_backfill:
        if _backfill_historical_groups(conn, cfg, db_path, trade_dates, T, freeze, sig_stats, s06,
                                       steps_doc, now, repair_backfill=args.repair_backfill,
                                       snapshot=snapshot, k=args.k):
            steps_changed = True

    conn.close()  # 回填段为 conn 最后使用点, 后续落盘/R2/notify 均不依赖 SQLite 连接

    # 迁移: 已有 seq1 缺 seq2/3/5 的历史组自动补齐(需求① 不丢已有 seq1 状态)
    if _backfill_missing_seqs(steps_doc["steps"], trade_dates, now, run_date=T):
        steps_changed = True

    if args.dry_run:
        log("DRY-RUN: 不落盘不 R2 不通知")
        print(json.dumps(plan_doc, ensure_ascii=False, indent=2))
        return 0

    # ---- 落盘: 本地 data/nextday_plan.json + 两树 static-site/data/ ----
    write_targets = [ROOT / "data", data_dir, GIT_REPO / "static-site" / "data"]
    written = []
    for d in write_targets:
        d.mkdir(parents=True, exist_ok=True)
        capture_write(atomic_write_json, d / "nextday_plan.json", plan_doc, indent=1)
        written.append(str(d / "nextday_plan.json"))

    if steps_changed:
        for sp in steps_paths:
            capture_write(atomic_write_json, sp, steps_doc, indent=1)
            written.append(str(sp))
        log(f"auto_trade_steps 落盘完成(steps_changed): {len(steps_doc['steps'])} 行")

    # 信号冻结快照落盘(覆盖首页近30交易日; 已固化日期在 _build_plan_for_day 内 guard 不覆盖)
    for sp in write_targets:
        sp.mkdir(parents=True, exist_ok=True)
        capture_write(atomic_write_json, sp / SNAPSHOT_FILE, snapshot, indent=1)
        written.append(str(sp / SNAPSHOT_FILE))
    log(f"信号冻结快照落盘: {len(snapshot.get('days', {}))} 日 -> {SNAPSHOT_FILE}")

    # ---- R2 上传(§22 三步同步; 盘后产物走 upload-data-files 段) ----
    # F2(2026-09-10): R2 失败不再静默 —— notify --severe + 最终退出码非 0。
    # 范围边界: 只对「会让线上停滞」的失败(R2 上传失败)告警; notify 通道自身波动
    # 不升级(计划已落盘本地, git/次日 deploy 兜底, 流程不要求在盘中强一致)。
    r2_rc = 0
    if not args.no_r2 and not args.dry_run:
        r2_files = ["nextday_plan.json"]
        # #106: 只要有 steps 变更(当日计划新增 / 历史回填补行 / 迁移补齐)就传, 不只看 plan(空计划日回填会漏传)
        if steps_changed:
            r2_files.append("auto_trade_steps.json")
        r2_files.append(SNAPSHOT_FILE)
        r2_rc = _uphold_plan_r2_upload(r2_files, T)

    # ---- 通知(邮件+飞书, 复用 notify.send 链路; 干跑阶段通知内容是「明日计划」) ----
    notify_rc = 0
    if not args.no_notify and not args.dry_run:
        if plan:
            lines = []
            for p in plan:
                lines.append(
                    f"明日计划: {p['etf_code']} {p['etf_name']} | 昨收 {p['prev_close']} | "
                    f"买入 {p['amount']//10000} 万元 | 信号: {p['signal']} | 跟踪分 {p['track_score']}"
                )
            subject = f"明日买入计划 {T}"
            body = "<br>".join(lines)
        else:
            subject = f"明日买入计划 {T}(空)"
            # 2026-09-24 空计划原因标注: 邮件 body 读后端 empty_reason(§22 前后端同源), 不再笼统「无信号或非交易日」
            _reason_txt = _EMPTY_REASON_CN.get(plan_doc.get("empty_reason") or "",
                                               "无买入信号或 T 日非交易日, 按规则不出买入计划")
            body = f"明日无买入计划。<br>原因: 信号日 {T} {_reason_txt}"
            _rdetail = plan_doc.get("empty_detail")
            if _rdetail:
                body += f"<br>细分: {_rdetail}"
        cmd = [PY, str(SCRIPT_DIR / "notify.py"), subject, body,
               "--dedup-key", f"nextday_plan_{T}", "--dedup-window", "86400",
               "--feishu-group", "follow"]
        log("notify: " + subject)
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            # #241 Pattern B / W2(2026-10-10): rc 无判别力(notify.py main() 所有出口恒
            # return 0)。改三态判据: sent=真发出; suppressed=被 dedup 窗口抑制(已发过,
            # 成功且已知, 不算失败); failed/未知=保守置 notify_rc=1 交包装层告警。
            out = (r.stdout or "") + "\n" + (r.stderr or "")
            state = notify_state(out)
            log(f"notify 退出码={r.returncode} state={state}")
            if state not in ("sent", "suppressed"):
                # F2: 关键 notify(计划已生成)失败 = 用户收不到次日计划, 属会让线上停滞的一环
                # (计划产物本身已落盘, 但通知是 PRD 阶段一交付物的显式出口, 失败必须非 0 暴露,
                # 由 nextday_plan.sh 包装层兜底再发 severe; 此处只在包装已存在基础上叠加非 0,
                # 不重复发 severe —— 本失败面(计划已生成仅通知未送达)由包装层
                # --dedup-key nextday_plan_fail 兜底; #247: py 此处不调 _severe_alert, 故包装层
                # 同键窗内无已发记录 ⇒ 不会被抑制, 照发(兜底不断层))
                log(f"⚠ notify 未发出 state={state} rc={r.returncode}"
                    f"(计划已生成但通知未送达, 退出码非 0 交包装层告警)")
                notify_rc = 1
        except Exception as e:
            log(f"⚠ notify 异常: {e}")
            notify_rc = 1

    log("落盘完成: " + ", ".join(written))
    # F2: 任一「会让线上停滞」的失败(R2 上传失败/关键 notify 失败)都让退出码非 0,
    # 交 nextday_plan.sh 包装层走 notify --severe + schedule_monitor 漏跑/退出码监控兜底。
    return 1 if (r2_rc or notify_rc) else 0


if __name__ == "__main__":
    # F2(#98): 主流程未捕获 Exception 兜底 —— 既有 exit 分支(error 均 return 非 0)已覆盖
    # 已知失败面, 此处兜「意外异常」(如产物结构新 bug/DB 读错), 不再只打 traceback 静默:
    # ①log 错误 ②notify.py --severe 告警(带 stderr) ③exit 非 0 → schedule_monitor 感知
    try:
        rc = main()
    except SystemExit:
        raise
    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        log(f"✗ 未捕获异常({type(e).__name__}): {e}\n{tb}")
        sys.exit(2)
    sys.exit(rc)
