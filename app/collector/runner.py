"""每日采集编排：读 config -> 采指标/指数/板块 -> 落库 -> 日志。

支持子集采集（pipeline 并行模式）：run(date, steps=[...]) 只跑指定 step，
不传 steps 则全跑（向后兼容）。step 名：
  metrics / indices / boards / industry_extras / stock_daily / baostock /
  mootdx / industry_width / width_history / futures / ad_line / turnover
依赖由调用方保证（如 width pipeline 传 ["mootdx","industry_width","width_history"]）。
"""
import os
import signal
import subprocess
import sys
import datetime as dt
from pathlib import Path

from ..db import get_conn
from ..calendar import last_trading_day
from .db_common import now_iso as _now
from . import fetchers
from .base import log_collect
from .index_pct import PCT_CHANGE_PRESERVE_SQL, fill_first_pct

# notify.py 路径（告警触发通知用，见 P3-②）
_NOTIFY_PY = Path(__file__).absolute().parent.parent.parent / "scripts" / "notify.py"




def _notify_fail_trace(subject: str, detail: str) -> None:
    """告警发送失败的落痕双通道（P1-E4，2026-08-23）。

    ① collect_log DB 行（metric_id=alert_notify）——log 扫描层/memory
      monitor-blindspot-exit0 可兜；② stderr 打印——进 launchd 重定向日志。
    落痕本身再失败只保留 stderr（已打出），不再向上放大阻塞采集。
    """
    print(f"[alert-notify] 告警发送失败 subject={subject!r} {detail}",
          file=sys.stderr, flush=True)
    try:
        log_collect(dt.datetime.now().strftime("%Y%m%d"), "alert_notify", "error",
                    f"{subject} | {detail}")
    except Exception:  # noqa: BLE001
        pass


def _notify(subject: str, body: str, *, dedup_key: str, dedup_window: int = 86400):
    """subprocess 调 scripts/notify.py 发告警（邮件+TG+飞书），失败不抛异常。

    2026-08-14 reviewer FAIL P3-②：覆盖率<95% 等采集异常仅 fail+=1 进日志不达用户，
    此处走 notify.py 触发通知。--dedup-key 一天一次防轰炸（same 日不重复告警）。
    2026-08-23 P1-E4（docs/bug-pattern-site-audit-20260823.md E 族）：原
    stdout/stderr 双 DEVNULL + except pass，告警通道自身故障时零痕迹——恰在
    最需要告警的时刻失聪。改为捕获子进程输出与返回码，非 0/异常/超时经
    _notify_fail_trace 落双通道痕迹；成功仍静默，主功能行为不变（check=False
    不阻塞采集、timeout=60 不变）。
    2026-10-14：实现下沉到 app/notify_hook.send_alert（与历史行改写审计共用单一实现，
    防「同一 notify.py 调用协议多份副本静默漂移」）；参数/行为逐字不变。
    """
    from ..notify_hook import send_alert
    send_alert(subject, body, dedup_key=dedup_key, dedup_window=dedup_window,
               severe=True, from_prefix="[告警]", timeout=60,
               fail_hook=_notify_fail_trace)


def _want(steps, name):
    """steps=None 跑全部；否则只跑 steps 中列出的 step。"""
    return steps is None or name in steps


def _mootdx_timeout_handler(signum, frame):  # noqa: ARG001
    """SIGALRM 处理器：mootdx step 超 30min 抛 TimeoutError 跳过，防阻塞 update_all。"""
    raise TimeoutError("mootdx step timeout 30min")


def _turnover_date_coverage(date_ymd, universe):
    """查 baostock_daily_raw 中目标日有数据的 code 数，返回 (count, reference)。

    用于 2026-08-14 update_all 提速 方案B：防部分采集静默用偏样本。
    覆盖率 = count / len(universe)。universe 取 turnover pipeline 的 todo 集
    （progress['r'] 有记录的 code）。异常返回 None。

    2026-08-14 reviewer FAIL P3-③：异常返回 None 在本函数=仅"快速告警"静默窗口，
    **数据写入拦截已下沉到 cleanup_d3d2.run_turnover() 内部逐日校验**（count <
    max(4000, 0.95×universe) 才跳过），故本函数异常不会静默放行偏样本写入——
    由 cleanup 兜底。本函数仅用于 runner 层的快速告警 + notify 触发。
    """
    try:
        from . import baostock_daily
        conn = baostock_daily.get_conn()
        try:
            n = conn.execute(
                "SELECT COUNT(DISTINCT code) FROM baostock_daily_raw WHERE date=?",
                (date_ymd,)).fetchone()[0]
        finally:
            conn.close()
        return int(n), len(universe)
    except Exception:  # noqa: BLE001
        return None


def upsert_metric(date, metric_id, value, source="akshare"):
    if metric_id == "usdcnh" or metric_id.startswith("usdcnh."):
        raise ValueError("FX must use the dedicated contract writer")
    # 陈旧/脏键停写(2026-11-30 数据卫生批): 清单单一事实源见 fetchers.STALE_METRIC_IDS。
    if metric_id in fetchers.STALE_METRIC_IDS:
        raise ValueError(f"stale metric id is write-disabled: {metric_id}")
    conn = get_conn()
    conn.execute(
        "INSERT INTO daily_metric (date, metric_id, value, source, updated_at) "
        "VALUES (?,?,?,?,?) "
        "ON CONFLICT(date, metric_id) DO UPDATE SET "
        "value=excluded.value, source=excluded.source, updated_at=excluded.updated_at "
        "WHERE daily_metric.source != 'manual' "
        "AND (excluded.metric_id NOT IN ('a_qvix_300','a_qvix_1000') "
        "OR excluded.source NOT IN ('rv_local','sse'))",
        (date, metric_id, value, source, _now()),
    )
    conn.commit()
    conn.close()


def upsert_metrics_many(metric_id, rows, source="akshare"):
    """rows: [(date, value), ...]；source 默认 akshare，异源兜底时传对应 source 标记
    (treasury/hkex/em/sse/rv_local 等,见 fetchers),便于溯源与前端降级透明化。"""
    if metric_id == "usdcnh" or metric_id.startswith("usdcnh."):
        raise ValueError("FX must use the dedicated contract writer")
    # 陈旧/脏键停写(2026-11-30 数据卫生批): 清单单一事实源见 fetchers.STALE_METRIC_IDS。
    if metric_id in fetchers.STALE_METRIC_IDS:
        raise ValueError(f"stale metric id is write-disabled: {metric_id}")
    conn = get_conn()
    conn.executemany(
        "INSERT INTO daily_metric (date, metric_id, value, source, updated_at) "
        "VALUES (?,?,?,?,?) "
        "ON CONFLICT(date, metric_id) DO UPDATE SET "
        "value=excluded.value, source=excluded.source, updated_at=excluded.updated_at "
        "WHERE daily_metric.source != 'manual' "
        "AND (excluded.metric_id NOT IN ('a_qvix_300','a_qvix_1000') "
        "OR excluded.source NOT IN ('rv_local','sse'))",
        [(d, metric_id, v, source, _now()) for d, v in rows],
    )
    conn.commit()
    conn.close()


def upsert_index_rows(rows, source="collect", caller: str | None = None):
    """整段 UPSERT index_daily；source 标记写入来源(T5)。

    source 取值: collect(行情源真实价) / intraday_snapshot(盘中快照反哺) / calc(计算法合成)。
    caller(2026-10-28 告警降噪 ★4): 历史行改写的**写入方**维度, 原样传给
    `history_audit.audit_index_rows_upsert`(分级判据: runner 中/大批量 ⇒ critical;
    计划内回填 ⇒ notice)。**每个调用点都必须显式传 caller**(值域见
    `history_audit.CALLER_VALUES`);缺省 None = 未登记 ⇒ 审计侧 fail-closed(WARN + mid/large
    判 critical)。字符串默认值会让漏标静默继承「runner」语义(2026-10-28 审查 F2 两处全历史
    回填就是这样漏的),故不再提供默认 caller。
    旧行为不变(全字段替换)，新增: ①写 source 列 ②T3 历史行改写审计(见下)。
    """
    conn = get_conn()
    # pct_change 首行补齐(2026-10-29 根治)：采集返回的 df 第一行没有「上一行 close」⇒
    # pct=None；而下方 ON CONFLICT 是整段覆盖 ⇒ 好值被抹成 NULL。写库前用库里更早的
    # 最近一条 close 补 prev(单一实现见 `index_pct.fill_first_pct`)；该序列真正的第一行
    # 仍保持 NULL(语义正确)。补算失败不阻断采集。
    try:
        rows = fill_first_pct(rows, conn)
    except Exception as e:  # noqa: BLE001
        print(f"[index-pct] 首行 pct 补算失败(不阻断): {type(e).__name__} {e}", flush=True)
    # T3 历史行改写审计(2026-10-14)：整段全历史 UPSERT 会覆盖历史行(date < 运行日)的值，
    # 此前零保护(docs/ops/trades-wipe-rootfix-20261014.md ③U2)。此处只对「已存在且值实质变化」
    # 的历史行记审计 + 告警(不禁止改写——源值确实可能被修正),新增行不算改写。
    # 审计失败不阻断采集主流程。
    try:
        from ..history_audit import audit_index_rows_upsert
        audit_index_rows_upsert(rows, conn=conn, caller=caller)
    except Exception as e:  # noqa: BLE001
        print(f"[history-audit] index_daily 历史行审计失败(不阻断): {type(e).__name__} {e}",
              flush=True)
    conn.executemany(
        "INSERT INTO index_daily (date, index_id, open, high, low, close, pct_change, amount, source) "
        "VALUES (?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(date, index_id) DO UPDATE SET "
        "open=excluded.open, high=excluded.high, low=excluded.low, close=excluded.close, "
        f"{PCT_CHANGE_PRESERVE_SQL}, "
        "amount=excluded.amount, source=excluded.source",
        [tuple(r) + (source,) for r in rows],
    )
    conn.commit()
    conn.close()


def upsert_board_rows(rows):
    conn = get_conn()
    conn.executemany(
        "INSERT INTO board_daily (date, board_type, board_name, pct_change, net_inflow) "
        "VALUES (?,?,?,?,?) "
        "ON CONFLICT(date, board_type, board_name) DO UPDATE SET "
        "pct_change=excluded.pct_change, net_inflow=excluded.net_inflow",
        rows,
    )
    conn.commit()
    conn.close()


def _collect_one_metric(m, date):
    """采集单个指标并落库/记日志。返回 (st, msg)，st ∈ {"ok","fail"}。

    ab-#38 提速：把 metrics 循环体抽成独立函数供 ThreadPool 并发调用。线程安全依据：
    upsert_metric/upsert_metrics_many/log_collect 各自 get_conn+commit+close（独立连接），
    fetchers 侧 _THROTTLE_LOCK 已线程安全；metrics 段无 V8 isolate 依赖（V8 只在
    fund_etf_hist_sina，metrics 段没有）。被跳过/derived 的指标返回 (None, None) 由
    调用方忽略。
    """
    if not m.get("enabled"):
        return None, None
    if m.get("type") == "derived":
        return None, None  # 综合分/衍生指标由 compute 模块产出
    mid = m["id"]
    if mid == "usdcnh":
        from ..fx_contract import activation_enabled
        if not activation_enabled():
            return None, "USD/CNH 历史合同待验证，通用采集停用"
        # 已激活: 只走专用 as-of 写库(纽约 17:00 收盘的上一完整日线), 通用 upsert 仍拒绝写 FX。
        try:
            from .fx_daily import collect_daily
            n, msg = collect_daily()
        except Exception as e:  # noqa: BLE001  采集失败不阻塞其它指标
            log_collect(date, mid, "error", f"{type(e).__name__}: {e}")
            return None, str(e)
        log_collect(date, mid, "ok" if n else "error", msg)
        return ("ok" if n else "error"), msg
    func = m.get("func", "")
    if not func or func == "TODO":
        return None, None  # 派生/专属采集器指标,主 pipeline 不采不记
    try:
        if func.startswith("direct:"):
            rows, msg = fetchers.collect_direct(m)
            if rows:
                upsert_metrics_many(mid, rows)
                log_collect(date, mid, "ok", f"{len(rows)} rows")
                return "ok", f"{len(rows)} rows"
            log_collect(date, mid, "error", msg)
            return "fail", msg
        elif func.startswith("tencent:"):
            val, msg, src = fetchers.collect_tencent(m, date)
            if val is not None:
                upsert_metric(date, mid, val, source=src)
                log_collect(date, mid, "ok", str(val))
                return "ok", f"{val:.4g}"
            log_collect(date, mid, "error", msg)
            return "fail", msg
        elif func in fetchers.SERIES_FUNCS:
            batches = fetchers.collect_series_batches(m)
            rows = [row for part, _, _ in batches for row in part]
            msg = "; ".join(text for _, text, _ in batches if text and text != "ok") or "ok"
            if rows:
                for part, _, src in batches:
                    if part:
                        upsert_metrics_many(mid, part, source=src)
                # msg 非 "ok" 时带 spike_guard 告警/异源兜底等，记入 collect_log 便于排查
                log_msg = f"{len(rows)} rows" if not msg or msg == "ok" else f"{len(rows)} rows; {msg}"
                log_collect(date, mid, "ok", log_msg)
                return "ok", log_msg
            log_collect(date, mid, "error", msg)
            return "fail", msg
        else:
            val, msg = fetchers.collect_snapshot(m, date)
            if val is not None:
                upsert_metric(date, mid, val)
                log_msg = str(val) if not msg or msg == "ok" else f"{val}; {msg}"
                log_collect(date, mid, "ok", log_msg)
                return "ok", log_msg
            log_collect(date, mid, "error", msg)
            return "fail", msg
    except Exception as e:  # noqa: BLE001
        log_collect(date, mid, "error", str(e))
        return "fail", str(e)


def _collect_one_index(idx, start, date):
    """采集单个指数并落库。返回 (iid, st, msg)。ab-#38 indices 并行。

    #467 P2-1(2026-12-31): 采集失败写 collect_log warn —— 此前指数主链失败只
    print + return, 前端采集健康度(queries.collect_health)完全不可见, 12-24~12-30
    thsc 主源退化 5 个交易日四层守卫全绿零告警(docs/ops/thsc-silent-fail-rca-20261231.md
    §3 看门狗缺口 1)。口径注意(与 fetchers._collect_ths_concept 内既有决定区分, 不是回归): 那条是
    「分年 chunk 缺失**观察型** warn, 数据整段仍可用, 当年特意不进 collect_log 怕
    黄点」; 本条是「**采集失败型**(整段没拿到), 真实故障必须可见」, 两类口径相反
    是设计使然。warn 而非 error: 数据有 15:35 快照反哺兜底(行不缺), 属降级非断供。
    """
    iid = idx["id"]
    try:
        rows, msg = fetchers.collect_index(idx, start, date)
        if rows:
            upsert_index_rows(rows, caller="runner")
            return iid, "ok", f"{len(rows)} rows"
        log_collect(date, iid, "warn", f"指数采集失败: {msg or '(无消息)'}")
        return iid, "fail", msg
    except Exception as e:  # noqa: BLE001
        log_collect(date, iid, "warn", f"指数采集异常: {type(e).__name__}: {e}")
        return iid, "fail", str(e)


def _is_sw_ths_source(idx):
    """indices 并行时首版保守策略：sw/ths 源保持串行（反爬敏感），其余源并行。

    按 func 判定：sw 用 index_hist_sw(swsresearch 源,反爬敏感)、ths 用
    index_hist_ths_concept(同花顺,反爬敏感)。其余(sina/csindex/tencent/hk/us/global)并行。
    """
    func = idx.get("func", "")
    return func.startswith("index_hist_sw") or func.startswith("index_hist_ths")


def run(date=None, verbose=True, steps=None):
    if date is None:
        date = last_trading_day()
        # 门控(2026-09-15,对齐 index_backfill.main 的 now.hour<15 回退):last_trading_day()
        # 在交易日当天未收盘(<15:00)仍返回今日,凌晨/盘前补跑(如 self_heal 00:07)会拿
        # 未开盘日期当目标,三源当日行必然空 -> 10 条「指数今日数据缺失」warn 误报。
        # 未收盘回退前一交易日(补昨天);盘后 17:50 now.hour>=15 不回退(补当日收盘)。
        _now = dt.datetime.now()
        if date == _now.strftime("%Y%m%d") and _now.hour < 15:
            date = last_trading_day(_now.date() - dt.timedelta(days=1))
    cfg = fetchers.load_config()
    ok = fail = 0
    details = []

    # 1) 单值指标（ab-#38 提速：ThreadPool 并行，最大慢指标决定总时长；env METRICS_WORKERS 可调）
    if _want(steps, "metrics"):
        from ..fx_contract import activation_enabled as _fx_on
        _m_list = [m for m in cfg.get("metrics", [])
                   if m.get("enabled") and m.get("type") != "derived"
                   # usdcnh 无通用 func, 由专用 as-of writer 采集; 仅在激活态纳入,
                   # 未激活时完全不采(不计入失败, 避免把「合同待验证」当采集故障)。
                   and ((m.get("func") and m.get("func") != "TODO")
                        or (m.get("id") == "usdcnh" and _fx_on()))]
        from concurrent.futures import ThreadPoolExecutor, as_completed
        _m_workers = int(os.environ.get("METRICS_WORKERS", "4"))
        with ThreadPoolExecutor(max_workers=_m_workers) as _ex:
            _futs = {_ex.submit(_collect_one_metric, m, date): m["id"] for m in _m_list}
            for _fut in as_completed(_futs):
                mid = _futs[_fut]
                try:
                    st, msg = _fut.result()
                except Exception as e:  # noqa: BLE001
                    st, msg = "fail", str(e)
                if st == "ok":
                    ok += 1
                    details.append((mid, "ok", msg))
                else:
                    fail += 1
                    details.append((mid, "fail", msg))

    # 2) 指数（拉近 400 天，等于自动回填）
    # ab-#38 提速：sw/ths 源保持串行（反爬敏感），其余源 ThreadPool 并行（env INDICES_WORKERS 可调）
    if _want(steps, "indices"):
        start = (dt.datetime.strptime(date, "%Y%m%d") - dt.timedelta(days=400)).strftime("%Y%m%d")
        _idx_all = [idx for idx in cfg.get("indices", []) if idx.get("enabled", True)]
        _idx_serial = [idx for idx in _idx_all if _is_sw_ths_source(idx)]
        _idx_par = [idx for idx in _idx_all if not _is_sw_ths_source(idx)]

        def _settle(iid, st, msg):
            nonlocal ok, fail
            if st == "ok":
                ok += 1
                details.append((iid, "ok", msg))
            else:
                fail += 1
                details.append((iid, "fail", msg))

        # 串行源：sw/ths（反爬敏感，逐源慢拉，复用原循环语义）
        # #467 P1-3(2026-12-31) thsc 连续失败熔断: 同花顺年线接口 12-24 起反爬拦截
        # 串行连发(RCA §1.2: 成功集合永远是配置顺序的连续前缀, 截断点 11-15 浮动),
        # 连续 3 个 thsc 概念失败 ⇒ 视为已被反爬掐断, 跳过当日剩余 thsc(各写一条
        # collect_log warn 供 P2 看门狗计数 + 前端黄点可见, 剩余标 skip 不发请求),
        # 不阻断 sw_/后续步骤; 次日自动再试, 数据由 15:35 盘中快照反哺兜底(行不缺,
        # 只是 source 停在合成行, 官方值待主链恢复覆盖)。防 RCA §1.6 的失败轰炸
        # (16 失败概念 × ~9 请求 ≈ 144 请求把拦截窗口顶得更久)。
        _thsc_streak = 0
        _thsc_broken = False
        for idx in _idx_serial:
            iid = idx["id"]
            if _thsc_broken and iid.startswith("thsc_"):
                log_collect(date, iid, "warn",
                           "thsc 熔断跳过: 当日已连续 3 个概念失败(反爬拦截), 剩余概念停采, "
                           "数据由盘中快照反哺兜底, 次日自动再试")
                details.append((iid, "skip", "熔断跳过(当日已连续 3 个 thsc 失败)"))
                fail += 1
                continue
            iid, st, msg = _collect_one_index(idx, start, date)
            if iid.startswith("thsc_"):
                _thsc_streak = _thsc_streak + 1 if st == "fail" else 0
                if _thsc_streak >= 3 and not _thsc_broken:
                    _thsc_broken = True
                    print(f"[warn] thsc 连续 {_thsc_streak} 个概念失败(反爬拦截), "
                          f"当日剩余 thsc 熔断跳过(快照反哺兜底, 次日再试)", flush=True)
            _settle(iid, st, msg)
        # 并行源：sina/csindex/tencent/hk/us/global/etf/futures
        if _idx_par:
            from concurrent.futures import ThreadPoolExecutor, as_completed
            _i_workers = int(os.environ.get("INDICES_WORKERS", "4"))
            with ThreadPoolExecutor(max_workers=_i_workers) as _ex:
                _futs = {_ex.submit(_collect_one_index, idx, start, date): idx["id"]
                         for idx in _idx_par}
                for _fut in as_completed(_futs):
                    iid = _futs[_fut]
                    try:
                        _, st, msg = _fut.result()
                    except Exception as e:  # noqa: BLE001
                        st, msg = "fail", str(e)
                    _settle(iid, st, msg)

        # step2 采后校验 + 多源补采（主源新浪当日延迟 -> baostock/腾讯兜底，
        # 避免首页涨幅 0% / 恐贪卡片缺失；详见 index_backfill.py）
        try:
            from .index_backfill import verify_and_backfill_indices
            bk_ok, bk_fail, bk_details = verify_and_backfill_indices(date, verbose=verbose)
            ok += bk_ok
            fail += bk_fail
            details.extend(bk_details)
        except Exception as e:  # noqa: BLE001
            if verbose:
                print(f"  [校验] 补采异常: {e}")

    # 3) 板块
    # #467 收尾 T1(2027-01-01): 失败也写 collect_log warn —— 与 _collect_one_index 的
    # P2-1 修法(runner.py:293/296)同病同修: 此前 boards 段失败只 append details 不进
    # collect_log, 前端采集健康度(queries.collect_health)与看门狗均不可见。只加失败
    # 落账, 成功路径行为不变(§23.7); metric 名用该段键 b["type"](boards 配置无 id 字段,
    # 与 index 段用 idx["id"] 的差异点)。warn 而非 error: 对齐 293/296 既有口径。
    if _want(steps, "boards"):
        for b in cfg.get("boards", []):
            if not b.get("enabled", True):
                continue
            try:
                rows, msg = fetchers.collect_board(b, date)
                if rows:
                    upsert_board_rows(rows)
                    ok += 1
                    details.append((b["type"], "ok", f"{len(rows)} rows"))
                else:
                    fail += 1
                    details.append((b["type"], "fail", msg))
                    log_collect(date, b["type"], "warn", f"板块采集失败: {msg or '(无消息)'}")
            except Exception as e:  # noqa: BLE001
                fail += 1
                details.append((b["type"], "fail", str(e)))
                log_collect(date, b["type"], "warn", f"板块采集异常: {type(e).__name__}: {e}")

    # 4) 行业资金流 + 换手率（F2，东财 fflow/kline 端点，非 clist 不被封）
    if _want(steps, "industry_extras"):
        try:
            from . import industry_extras
            res = industry_extras.collect_industry_extras(verbose=verbose)
            ok += res["ok"]
            fail += res["fail"]
            details.extend(res["details"])
        except Exception as e:  # noqa: BLE001
            fail += 1
            details.append(("industry_extras", "fail", str(e)))

    # 5) 全 A 股日线增量更新（D1，东财 push2his，封 IP 时跳过不阻塞其它采集）
    # 仅对已有 progress 的 code 增量（已 backfill 过的）；未 backfill 的由
    # `python -m app.collector.stock_daily full` 手动跑（避免 scheduler 触发 5500 只全量回填）。
    if _want(steps, "stock_daily"):
        try:
            from . import stock_daily
            # T2 同款防护(2026-08-27):库为事实源,progress 只作加速缓存;
            # reconciled load 防残缺/空 progress(伪兜底,见 E28)放大成 todo 缩水
            prog, _fixed = stock_daily.load_progress_reconciled()
            todo = [c for c in prog.keys()]  # 已 backfill 的 code 子集
            if todo:
                res = stock_daily.run_batch(todo, incremental=True, verbose=verbose)
                ok += res["ok"]
                fail += res["fail"]
                details.append(("stock_daily", "ok" if res["fail"] == 0 else "fail",
                                f"+{res['total_rows']} rows, {res['ok']} ok/{res['fail']} fail "
                                f"({len(todo)} codes)"))
            else:
                details.append(("stock_daily", "ok", "skip (no progress yet, run `stock_daily full` manually)"))
        except stock_daily.CooldownError as e:
            # 封 IP：不阻塞主采集，记 fail 等下次 scheduler 重试
            # #472(2027-01-02, 用户拍板①全补): 失败也写 collect_log warn —— 与 #467
            # 收尾 T1(boards 段)/ _collect_one_index P2-1(runner.py:293/296)同病同修,
            # 此前 8 段失败只 append details 不进 collect_log, 前端采集健康度
            # (queries.collect_health)与看门狗均不可见。只加失败落账, 成功路径行为
            # 不变(§23.7); 不改任何采集/判定/重试逻辑(纯观测补齐)。warn 而非 error:
            # 对齐 293/296 既有口径。轰炸面实测(云上 76 个生产 update_all 日志, 2027-01-02):
            # 11 个 metric 键整段 fail 仅 mootdx timeout 17 天(10-26~11-26, 11-30 组7
            # 预算修复后 0 次), 其余全 0 ⇒ 落账不产生常态黄点。部分失败(res["fail"]>0,
            # mootdx 45/76 天常发 15/5225 只)不落账 —— 属整段采到数据的降级非断供,
            # 落账会常态黄点, 详见 docs/ops 报告。
            fail += 1
            details.append(("stock_daily", "fail", f"cooldown (剩余 {len(e.remaining_codes)})"))
            log_collect(date, "stock_daily", "warn",
                        f"全A日线采集失败(封IP冷却): cooldown (剩余 {len(e.remaining_codes)})")
        except Exception as e:  # noqa: BLE001
            fail += 1
            details.append(("stock_daily", "fail", str(e)[:150]))
            log_collect(date, "stock_daily", "warn",
                        f"全A日线采集异常: {type(e).__name__}: {e}")

    # 6) BaoStock 日线增量更新 -- 默认跳过：baostock_daily_raw 仅手动 cleanup_d3d2 读，
    # 日常看板/导出不依赖（全 A 股日线主力是 mootdx_daily）。5072 codes 串行 + 45% 失败
    # 重试耗时 ~1h，故日常不跑；需补数据时手动 `python -m app.collector.baostock_daily recent`，
    # 或设环境变量 RUN_BAOSTOCK=1 临时启用本步。
    if _want(steps, "baostock"):
        if os.environ.get("RUN_BAOSTOCK"):
            try:
                from . import baostock_daily, baostock_parallel
                prog = baostock_daily.load_progress()
                # 2026-07-23 修复：progress 可能只有部分 code（历史全量 backfill 未跑完），
                # 跑前先 reconcile 从 DB 重建（与 turnover step 同口径），否则 todo 只含
                # progress 已有的少数 code，致 run_update 只采少数 code
                if len(prog) < 4000:
                    print(f"[baostock] progress 只有 {len(prog)} codes < 4000，先 reconcile 从 DB 重建", flush=True)
                    baostock_daily.reconcile()
                    prog = baostock_daily.load_progress()
                todo = [c for c, v in prog.items() if v.get("r")]  # 已 backfill recent 段的 code
                if todo:
                    res = baostock_parallel.run_update_parallel(
                        # T1(2026-08-27 数据源韧性批):默认 workers 3->1。baostock 官方
                        # 为单连接串行模型,同 IP 多并发连接本身即风控诱因——8-14 与 8-25 起
                        # 两轮 10001011 黑名单封禁均发生在 3 并发时期;降为单 worker + 请求间
                        # 限速(BAOSTOCK_QUERY_INTERVAL/BAOSTOCK_FAIL_BACKOFF,
                        # 见 baostock_worker.py)防封禁面扩大。需提速时显式设
                        # env BAOSTOCK_WORKERS=N 自担风险。
                        todo, n_workers=int(os.environ.get("BAOSTOCK_WORKERS", "1")),
                        verbose=verbose)
                    ok += res["ok"]
                    fail += res["fail"]
                    details.append(("baostock_daily", "ok" if res["fail"] == 0 else "fail",
                                    f"+{res['total_rows']} rows, {res['ok']} ok/{res['fail']} fail "
                                    f"({len(todo)} codes, parallel)"))
                    # ab-#37 A3:熔断 relay 到 runner + 告警(账号/IP 级封禁,非账号问题不
                    # 盲试重跑,直接告警用户,窗口 86400 一天一次防轰炸)
                    if res.get("blacklisted"):
                        _notify(
                            "[告警] baostock 封禁熔断(10001011)",
                            "<b>baostock 采集检测到账号/IP 级封禁(10001011)</b><br>"
                            f"本轮 {res.get('blacklist_workers', 0)} 个 worker 熔断,共享短路 "
                            f"(ok={res['ok']} fail={res['fail']})。<br>"
                            f"请检查 baostock 账号是否被封;解封后重跑 "
                            f"<code>python -m app.collector.baostock_daily rebackfill</code>。",
                            dedup_key="baostock_blacklist", dedup_window=86400,
                        )
                else:
                    details.append(("baostock_daily", "ok", "skip (no progress)"))
            except Exception as e:  # noqa: BLE001
                fail += 1
                details.append(("baostock_daily", "fail", str(e)[:150]))
                log_collect(date, "baostock_daily", "warn",
                            f"baostock 日线采集异常: {type(e).__name__}: {e}")
        else:
            details.append(("baostock_daily", "ok",
                            "skip (日常不跑; 需时 RUN_BAOSTOCK=1 或手动 `baostock_daily recent`)"))

    # 7) mootdx 日线增量更新（D1 主力，TCP 7709 不封 IP，akshare 东财封锁后改用）
    # progress 非空：仅对已 backfill 的 code 增量（避免 scheduler 触发 mootdx 全量
    #   回填——mootdx TCP 串行 5527 只~7h 会阻塞 update_all）。
    # progress 为空（mootdx 从未跑过）：不再静默 skip，直接走异源兜底链
    #   run_failover(腾讯->baostock->akshare) 采 all_codes（均 HTTP 源，不阻塞
    #   scheduler；2016-至今近 10 年段，1990-2015 老段由 `baostock_daily old` 单独补）。
    #   fallback 写 mootdx_progress.json，mootdx 恢复后自动回归主力。**不走
    #   run_batch 全量**（mootdx 7h）以遵守"防 scheduler 全量回填"设计约束。
    if _want(steps, "mootdx"):
        # 30min 超时保护（P0-b，2026-07-22）：mootdx 7/17 起 bestip 全空 + baostock
        # fallback 串行 5527 只~7h，7-21 18:03 阻塞 width pipeline 被 SIGTERM 杀（只采
        # 85 只）。signal.alarm 主线程同步调用最简（pipeline.sh 各 step 独立子进程，
        # run() 在主线程）；SIGALRM 中断 socket syscall 抛 TimeoutError，跳过 mootdx
        # step 继续跑 industry_width/width_history（用已有数据算），防复发。
        # 2026-11-30 组7: 兜底链内部另有 MOOTDX_FAILOVER_BUDGET=1500s 总预算(留 300s
        # 梯度), 预算用尽存 progress 断点次日接力, 不被 SIGALRM 杀半截。
        _prev_sigalrm = signal.signal(signal.SIGALRM, _mootdx_timeout_handler)
        signal.alarm(1800)  # 30min
        try:
            try:
                from . import mootdx_daily
                # T2(2026-08-27 数据源韧性批):裸 load 换 reconciled(load ∪ DB 对账,
                # 库为事实源)。7/21 SIGTERM 事故把 progress 宇宙抹成 85 只后,这里的
                # todo=list(prog.keys()) 就是缩水执行面——每日只采 84 只致宽度链断供
                # 37 天。reconcile 后宇宙恢复全量,停服日由异源兜底链断点续传。
                prog, _fixed = mootdx_daily.load_progress_reconciled()
                if prog:
                    todo = list(prog.keys())  # 已 backfill 的 code 子集
                    # update_all 自动路径用更激进的熔断阈值(15 < 默认 50)：部分故障
                    # (批量全 empty)15 只×5s≈75s 即切异源兜底链，比默认 250s
                    # 快 3 倍；整体故障(client init 失败)已在 run_batch 秒级切兜底。
                    # 正常偶发 empty 不会连续 15 只，误触发风险低。CLI full/update 手动
                    # 跑仍用默认 50(容错优先，避免误切)。
                    res = mootdx_daily.run_batch(todo, incremental=True, verbose=verbose,
                                                 consecutive_fail_limit=15)
                    ok += res["ok"]
                    fail += res["fail"]
                    fb_tag = ""
                    if res.get("fallback_used"):
                        fb_tag = f", failover={res.get('fallback_by_source')}"
                    details.append(("mootdx_daily", "ok" if res["fail"] == 0 else "fail",
                                    f"+{res['total_rows']} rows, {res['ok']} ok/{res['fail']} fail "
                                    f"({len(todo)} codes{fb_tag})"))
                else:
                    # progress 空：mootdx 从未跑过，直接走异源兜底链采 all_codes
                    # （跳过 mootdx 尝试；不走 run_batch 全量避免 7h 阻塞 scheduler）。
                    all_codes = mootdx_daily.load_codes()
                    today = dt.date.today().strftime("%Y%m%d")
                    fb = mootdx_daily.run_failover(
                        all_codes, progress=prog, incremental=True,
                        today=today, verbose=verbose)
                    mootdx_daily.save_progress(prog)  # fallback 内部定期存盘，补末尾
                    ok += fb["ok"]
                    fail += len(all_codes) - fb["ok"]
                    details.append(("mootdx_daily", "ok" if fb["ok"] else "fail",
                                    f"failover({fb['by_source']}): +{fb['rows']} rows, "
                                    f"{fb['ok']} ok/{len(all_codes) - fb['ok']} fail "
                                    f"({len(all_codes)} codes, progress was empty)"))
            except TimeoutError:
                fail += 1
                details.append(("mootdx_daily", "fail",
                                "timeout 30min, skip (后续 industry_width/width_history 用已有数据算)"))
                log_collect(date, "mootdx_daily", "warn",
                            "mootdx 日线采集超时: timeout 30min, skip (后续宽度用已有数据算)")
            except Exception as e:  # noqa: BLE001
                fail += 1
                details.append(("mootdx_daily", "fail", str(e)[:150]))
                log_collect(date, "mootdx_daily", "warn",
                            f"mootdx 日线采集异常: {type(e).__name__}: {e}")
        finally:
            signal.alarm(0)  # 取消未触发的 alarm
            signal.signal(signal.SIGALRM, _prev_sigalrm)  # 恢复原 handler

    # 8) 行业内宽度增量更新（F3，mootdx 增量后算近 15 天行业内涨跌/涨停/炸板）
    if _want(steps, "industry_width"):
        try:
            from . import industry_width
            res = industry_width.run_recent(days=15)
            if "error" in res:
                details.append(("industry_width", "ok", f"skip ({res['error']})"))
            else:
                details.append(("industry_width", "ok",
                                f"+{res.get('computed_rows',0)} rows recent"))
        except Exception as e:  # noqa: BLE001
            fail += 1
            details.append(("industry_width", "fail", str(e)[:150]))
            log_collect(date, "industry_width", "warn",
                        f"行业内宽度重算异常: {type(e).__name__}: {e}")

    # 9) 全市场宽度近期重算（D2，mootdx 增量后算近 30 天宽度，覆盖漏跑工作日）
    #    run_recent 从 mootdx_daily_raw 算 zt/dt/zb/seal_rate/up/down/amount，不依赖
    #    collect_snapshot 当日快照。漏跑工作日（如周一忘周二跑）下次执行时重算近 30 天
    #    自动补全。A1 近端值保护：up/down/amount 跳过已有 akshare 值的日期；zt/dt/zb
    #    全段覆盖（收盘封板口径替代 zt_pool 触板口径）。upsert WHERE source != 'manual'。
    if _want(steps, "width_history"):
        try:
            from . import width_history
            res = width_history.run_recent(days=30)
            if "error" in res:
                details.append(("width_history", "ok", f"skip ({res['error']})"))
            else:
                details.append(("width_history", "ok",
                                f"+{res.get('computed_days',0)} days recent"))
        except Exception as e:  # noqa: BLE001
            fail += 1
            details.append(("width_history", "fail", str(e)[:150]))
            log_collect(date, "width_history", "warn",
                        f"全市场宽度重算异常: {type(e).__name__}: {e}")

    # 9b) 北交所宽度近期重算（#101 方案C，FAPI 采集后独立指标组 a_bj_*，不动主宽度）
    #    FAPI daily-k-10d dump 含北交所 920 段（341 只），30% 涨跌停档独立判定；
    #    与主宽度纯解耦（AD线/恐贪/涨停判定全冻结，§23.7）。数据断供则 skip 不 fail
    #    （北交所宽度是新增指标，缺供不影响既有功能）。
    if _want(steps, "bj_width"):
        try:
            from . import bj_width
            res = bj_width.run_recent(days=35)
            if "error" in res:
                details.append(("bj_width", "ok", f"skip ({res['error']})"))
            else:
                details.append(("bj_width", "ok",
                                f"+{res.get('computed_days',0)} days recent"))
        except Exception as e:  # noqa: BLE001
            fail += 1
            details.append(("bj_width", "fail", str(e)[:150]))
            log_collect(date, "bj_width", "warn",
                        f"北交所宽度重算异常: {type(e).__name__}: {e}")

    # 10) 期货机构净多空持仓采集 + 准确率计算
    if _want(steps, "futures"):
        try:
            from . import futures_position as fp_collector
            fp_collector.collect_daily(date)
            details.append(("futures_position", "ok", f"collected {date}"))
            ok += 1
        except Exception as e:  # noqa: BLE001
            fail += 1
            details.append(("futures_position", "fail", str(e)[:150]))
            log_collect(date, "futures_position", "warn",
                        f"期货持仓采集异常: {type(e).__name__}: {e}")

        try:
            from ..compute.futures_position import compute_accuracy
            n_acc = compute_accuracy(date=date)
            details.append(("futures_accuracy", "ok", f"{n_acc} rows"))
            ok += 1
        except Exception as e:  # noqa: BLE001
            fail += 1
            details.append(("futures_accuracy", "fail", str(e)[:150]))
            log_collect(date, "futures_accuracy", "warn",
                        f"期货持仓准确率计算异常: {type(e).__name__}: {e}")

    # 11) AD Line（腾落线）+ 涨跌家数比
    # 注：compute/runner.run() 也会算 ad_line，此处保留供全跑模式向后兼容；
    # pipeline 模式下由对应 pipeline 跑 compute_runner 覆盖，本步可被 steps 排除。
    if _want(steps, "ad_line"):
        try:
            from ..compute.ad_line import compute_ad_line, store_ad_line
            out = compute_ad_line()
            n = store_ad_line(out)
            details.append(("ad_line", "ok", f"{n} rows derived"))
            ok += 1
        except Exception as e:  # noqa: BLE001
            fail += 1
            details.append(("ad_line", "fail", str(e)[:150]))
            log_collect(date, "ad_line", "warn",
                        f"AD线计算异常: {type(e).__name__}: {e}")

    # 12) 换手率分布（BaoStock 增量 -> cleanup_d3d2 算 a_turnover_* 入 daily_metric）
    # a_turnover_mean/median/p90/p10/gt5_pct 是大盘信号 A股「换手率分布分位数」「换手率>5%
    # 家数占比」图表数据源。baostock_daily_raw 增量慢（5527 codes 串行 ~10-30min），
    # 仅 RUN_BAOSTOCK=1 时跑（turnover pipeline 设此 env）；cleanup_d3d2 增量快（只算新
    # 交易日），总是跑。历史根因：本步曾不自动跑 -> a_turnover 停滞 9 天（2026-07-15 修复）。
    if _want(steps, "turnover"):
        if os.environ.get("RUN_BAOSTOCK"):
            try:
                from . import baostock_daily, baostock_parallel
                prog = baostock_daily.load_progress()
                # 2026-07-23 修复：progress 可能只有部分 code（历史全量 backfill 未跑完），
                # 跑前先 reconcile 从 DB 重建，否则 todo 只含 progress 已有的少数 code，
                # 致 run_update 只采少数 code -> a_turnover_* 5项 缺 T 日数据角标滞后
                if len(prog) < 4000:
                    print(f"[turnover] progress 只有 {len(prog)} codes < 4000，先 reconcile 从 DB 重建", flush=True)
                    baostock_daily.reconcile()
                    prog = baostock_daily.load_progress()
                todo = [c for c, v in prog.items() if v.get("r")]
                if todo:
                    res = baostock_parallel.run_update_parallel(
                        # T1(2026-08-27 数据源韧性批):默认 workers 3->1。baostock 官方
                        # 为单连接串行模型,同 IP 多并发连接本身即风控诱因——8-14 与 8-25 起
                        # 两轮 10001011 黑名单封禁均发生在 3 并发时期;降为单 worker + 请求间
                        # 限速(BAOSTOCK_QUERY_INTERVAL/BAOSTOCK_FAIL_BACKOFF,
                        # 见 baostock_worker.py)防封禁面扩大。需提速时显式设
                        # env BAOSTOCK_WORKERS=N 自担风险。
                        todo, n_workers=int(os.environ.get("BAOSTOCK_WORKERS", "1")),
                        verbose=verbose)
                    ok += res["ok"]
                    fail += res["fail"]
                    details.append(("baostock_turnover", "ok" if res["fail"] == 0 else "fail",
                                    f"+{res['total_rows']} rows, {res['ok']} ok/{res['fail']} fail "
                                    f"({len(todo)} codes, parallel)"))
                    # ab-#37 A3:熔断 relay 到 runner + 告警(账号/IP 级封禁,window 86400 防轰炸)
                    if res.get("blacklisted"):
                        _notify(
                            "[告警] baostock 封禁熔断(10001011)",
                            "<b>baostock 采集检测到账号/IP 级封禁(10001011)</b><br>"
                            f"本轮 {res.get('blacklist_workers', 0)} 个 worker 熔断,共享短路 "
                            f"(ok={res['ok']} fail={res['fail']})。<br>"
                            f"请检查 baostock 账号是否被封;解封后重跑 "
                            f"<code>python -m app.collector.baostock_daily rebackfill</code>。",
                            dedup_key="baostock_blacklist", dedup_window=86400,
                        )
                    # 2026-08-14 方案B：当日覆盖率 <95% 时记 skipped_partial 告警。
                    # 真正的写入拦截已下沉到 cleanup_d3d2.run_turnover() 内部统一处理
                    # （reviewer FAIL P2-2），本处只保留快速告警，不阻断 run_turnover 调用
                    # ——否则会漏掉"历史待补日(如 8-14)在下次增量重算时被 cleanup 拦截"的兜底。
                    _cov = _turnover_date_coverage(date, todo)
                    if _cov is not None and _cov[0] < 0.95 * _cov[1]:
                        fail += 1
                        details.append(("baostock_turnover", "skipped_partial",
                                        f"当日{date}覆盖率 {_cov[0]}/{_cov[1]} "
                                        f"({_cov[0]/_cov[1]*100:.1f}%) <95%，该日偏样本将由 "
                                        f"cleanup_d3d2 拦截不写(待回补)"))
                        print(f"  [turnover] 告警: {date} 覆盖率 "
                              f"{_cov[0]/_cov[1]*100:.1f}% <95%，a_turnover_* 该日偏样本由 "
                              f"cleanup_d3d2 拦截不写，待 baostock 回补(见 rebackfill 命令)", flush=True)
                        # P3-②：告警不达用户(仅 fail+=1 进日志)，走 notify.py 通知用户
                        _notify(
                            f"[告警] baostock 当日覆盖率不足 {date} "
                            f"({_cov[0]/_cov[1]*100:.1f}%)",
                            f"<b>baostock {date} 采集覆盖率不足</b><br>"
                            f"覆盖率 {_cov[0]}/{_cov[1]} = {_cov[0]/_cov[1]*100:.1f}% &lt; 95%"
                            f"，a_turnover_* 该日偏样本已拦截不写。<br>"
                            f"待 baostock 封禁解除后 <code>python -m app.collector.baostock_daily "
                            f"rebackfill {date}</code> 补码并重跑 turnover。",
                            dedup_key="baostock_turnover_partial", dedup_window=86400,
                        )
                else:
                    details.append(("baostock_turnover", "ok", "skip (no progress)"))
            except Exception as e:  # noqa: BLE001
                fail += 1
                details.append(("baostock_turnover", "fail", str(e)[:150]))
                log_collect(date, "baostock_turnover", "warn",
                            f"baostock 换手率采集异常: {type(e).__name__}: {e}")
        else:
            details.append(("baostock_turnover", "ok",
                            "skip (需 RUN_BAOSTOCK=1; turnover pipeline 已设)"))
        # 算换手率分布（增量，快；部分采集日由 cleanup_d3d2.run_turnover 内部按
        # count < max(4000, 0.95×universe) 统一拦截跳过，待 baostock 补全后重跑自动补回）
        try:
            from . import cleanup_d3d2
            tres = cleanup_d3d2.run_turnover()
            if "error" in tres:
                details.append(("turnover_dist", "ok", f"skip ({tres['error']})"))
            else:
                details.append(("turnover_dist", "ok",
                                f"+{tres.get('days', 0)} days, {tres.get('written', 0)} rows, "
                                f"skipped_partial={tres.get('skipped_partial', 0)}"))
                ok += 1
        except Exception as e:  # noqa: BLE001
            fail += 1
            details.append(("turnover_dist", "fail", str(e)[:150]))
            log_collect(date, "turnover_dist", "warn",
                        f"换手率分布计算异常: {type(e).__name__}: {e}")

    if verbose:
        print(f"=== 采集 {date} 完成 (steps={steps or 'all'}): ok={ok} fail={fail} ===")
        for mid, st, msg in details:
            print(f"  [{st:>4}] {mid:<26} {msg}")
    return {"ok": ok, "fail": fail, "details": details}


if __name__ == "__main__":
    d = sys.argv[1] if len(sys.argv) > 1 else None
    run(d)
