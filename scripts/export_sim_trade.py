#!/usr/bin/env python3
"""export_sim_trade.py - 把模拟交易账本导出成 admin 工作台可展示的 JSON。

数据链路: data/sim_trade.db(append-only 账本)
        -> scripts/export_sim_trade.py(本脚本, 原子写)
        -> static-site/data/simtrade.json(公开静态产物)
        -> admin/ops.html「模拟交易」tab 渲染。

输出区块:
  1. positions  当前持仓(有有效买入、未平仓): 标的/买入日/成本价/份额/最新价/浮动盈亏
                + buy_trigger_id/sell_trigger_id(双向链接触发器日志; 历史 NULL=legacy)
  2. trades     成交流水(近 N 条, 买/卖/价格/份额/费用/滑点估算)
                + trigger_id/trigger_status/trigger_origin/trigger_count(+legacy_events)
  3. closed_positions  已平仓逐笔配对明细(admin「总盈亏」弹窗数据, 用户需求 #392):
                标的/买卖日与价/份额/profit_calc/profit_real/legacy 口径标记/该笔费用;
                与 summary 同源同算式(行集/行序=review 的 closed 排序, 每行盈亏=review
                同一函数 _row_profit), Σ逐行 == summary.total_profit 逐位一致(测试断言)
  4. summary    累计指标, calc(回测等价)与 real(真实可执行)双口径分开,
                算法直接复用 sim_trade_review.review(不重写指标实现)
  5. backfill   可选「回填全史对照」(--backfill-db 指定, 未配置则 available=false)
  6. runs       最近 3 个业务日四阶段运行状态(账本事件 + 每日 JSONL 日志)
  7. triggers   逐笔触发器日志(近 N 条, --trigger-recent, 默认 200) + trigger_meta/trigger_stats

公开面白名单: 触发器行的 request_payload/response_payload/broker_account 等未来真实客户端
原始报文/资金账号一律不导出(simtrade.json 是公开静态产物)。``export_triggers`` 的
``skip`` 集合按**列名显式**列出 ``broker_account``,不依赖 SELECT 列表形状;即使未来
``SELECT *`` 新增列或列顺序变化,也不会把账号带进公开产物。

空库/账本尚未建立也必须产出合法 JSON(空数组 + 状态说明), 前端不白屏。
所有账本读取走 sim_trade_db.connect(), 不裸连(保证 recursive_triggers=ON 的同一路径)。

用法:
  python3 scripts/export_sim_trade.py --db data/sim_trade.db \
      --out static-site/data/simtrade.json \
      --etf-db data/etf_national_team.db   # 不传则不取价: 未平仓最新价为空(不做隐式路径回退)
  python3 scripts/export_sim_trade.py --backfill-db /tmp/sim_trade_backfill.db
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
for p in (str(SCRIPT_DIR), str(ROOT / "static-site")):
    if p not in sys.path:
        sys.path.insert(0, p)

import sim_trade_db as db  # noqa: E402
import sim_trade_review as review_mod  # noqa: E402

SCHEMA_VERSION = 2
STAGES = ("signal", "buy_fill", "sell_order", "settle")
MAX_RUN_DAYS = 3
MAX_LEGACY_EVENTS = 10


def _has_table(con, name: str) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                       (name,)).fetchone() is not None


def _has_column(con, table: str, column: str) -> bool:
    try:
        return column in {r[1] for r in con.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.Error:
        return False


_ABS_PATH_RE = re.compile(r"(?<![\w.-])/(?:home|Users|tmp|private|var|etc|root)/[^\s\"',;]*")


def _scrub(value):
    """公开 JSON 不泄服务器绝对路径(C9): 递归替换字符串里的绝对路径。"""
    if isinstance(value, str):
        return _ABS_PATH_RE.sub("<path>", value)
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()}
    return value


def _get(row, key, default=None):
    """sqlite3.Row 安全取值: 旧库视图/列尚未迁移时返回默认值(向后兼容旧缓存库)。"""
    try:
        return row[key]
    except (KeyError, IndexError):
        return default


def _json_loads(raw):
    if not raw:
        return {}
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError):
        return {}


def _fee_of(row):
    """从 fee_config 的 real 段取费用/滑点(真实口径); 缺失返回 None。"""
    cfg = _json_loads(row["fee_config"])
    real = cfg.get("real") if isinstance(cfg.get("real"), dict) else {}
    gross = real.get("gross")
    net = real.get("net")
    fee = round(float(gross) - float(net), 4) if gross is not None and net is not None else None
    slip_rate = (real.get("quote") or {}).get("slippage") if isinstance(real.get("quote"), dict) else None
    slip = round(float(gross) * float(slip_rate), 4) if gross is not None and slip_rate is not None else None
    return fee, slip, slip_rate


def _etf_latest(etf_con, code: str) -> dict | None:
    if etf_con is None or not code:
        return None
    try:
        row = etf_con.execute(
            "SELECT date, close FROM etf_daily WHERE etf_code=? AND close IS NOT NULL "
            "ORDER BY date DESC LIMIT 1", (code,)).fetchone()
    except sqlite3.Error:
        return None
    return {"date": row[0], "close": float(row[1])} if row else None


def export_positions(con, etf_con=None) -> list[dict]:
    rows = con.execute(
        "SELECT * FROM v_sim_trade_position ORDER BY signal_date DESC, etf_code").fetchall()
    out = []
    for r in rows:
        if not r["buy_fill_id"] or r["closed"]:
            continue
        latest = _etf_latest(etf_con, r["etf_code"])
        shares = float(r["buy_shares_real"] or 0)
        # 视图不带 fee_config, 按 buy_fill_id 回查买入成交的真实费率净额
        # 2026-12-11 顺带回查买入成交口径 2 列(旧库无列 → NULL, 不报错):
        # legacy 行(price_kind=open / execution_mode NULL)=开盘价旧口径, UI 持仓成本价据此标注
        _buy_select = "fee_config"
        if _has_column(con, "sim_trade_fill", "price_kind"):
            _buy_select += ", price_kind"
        else:
            _buy_select += ", NULL AS price_kind"
        if _has_column(con, "sim_trade_fill", "execution_mode"):
            _buy_select += ", execution_mode"
        else:
            _buy_select += ", NULL AS execution_mode"
        # 2026-12-27(#451): 顺带回查 fill_rule / feasibility_status, 供持仓表标注
        # 「开盘价兜底(09:50 无 bar)」角标(quote_at_action 下 settle 用 etf_daily 开盘价兜底
        # 的成交 fill_rule=backfill_etf_open、feasibility=unverified_no_bar;旧库无列 → NULL)。
        if _has_column(con, "sim_trade_fill", "fill_rule"):
            _buy_select += ", fill_rule"
        else:
            _buy_select += ", NULL AS fill_rule"
        if _has_column(con, "sim_trade_fill", "feasibility_status"):
            _buy_select += ", feasibility_status"
        else:
            _buy_select += ", NULL AS feasibility_status"
        buy_fee_row = con.execute(
            "SELECT " + _buy_select + " FROM sim_trade_fill WHERE fill_id=?",
            (r["buy_fill_id"],)).fetchone()
        cfg = _json_loads(buy_fee_row[0] if buy_fee_row else None)
        price = latest["close"] if latest else None
        market_value = round(price * shares, 2) if price is not None and shares else None
        profit = None
        profit_pct = None
        if r["sell_fill_kind"] == "mark" and r["profit_mark"] is not None:
            profit = round(float(r["profit_mark"]), 2)
        elif market_value is not None:
            real_net = ((cfg.get("real") or {}).get("net")) if isinstance(cfg.get("real"), dict) else None
            if real_net is not None:
                profit = round(market_value - float(real_net), 2)
        amount = float(r["amount"] or 10000)
        if profit is not None and amount:
            profit_pct = round(profit / amount * 100, 2)
        out.append({
            "etf_code": r["etf_code"], "etf_name": r["etf_name"],
            "signal_date": r["signal_date"], "exec_date": r["exec_date"],
            "sell_due_date": r["sell_due_date"], "amount": amount,
            "buy_date": r["buy_fill_date"], "buy_price": r["buy_price_raw"],
            # 买入成交口径(2026-12-11): legacy 行(open/execution_mode NULL)=开盘价旧口径, UI 标注
            "buy_price_kind": (buy_fee_row["price_kind"] if buy_fee_row else None),
            "buy_execution_mode": (buy_fee_row["execution_mode"] if buy_fee_row else None),
            # 2026-12-27(#451): fill_rule=backfill_etf_open + feasibility=unverified_no_bar
            # ⇒ quote_at_action 下 settle 用开盘价兜底(09:50 无 bar), UI 挂角标说明
            "buy_fill_rule": (buy_fee_row["fill_rule"] if buy_fee_row else None),
            "buy_feasibility_status": (buy_fee_row["feasibility_status"] if buy_fee_row else None),
            "shares": shares or None, "buy_cost": r["buy_cost"],
            "latest_price": price, "latest_date": latest["date"] if latest else None,
            "market_value": market_value, "profit": profit, "profit_pct": profit_pct,
            "price_source": "etf_daily" if latest else ("mark" if r["sell_fill_kind"] == "mark" else "unavailable"),
            "mark_profit": r["profit_mark"],
            # 双向关联(2026-11-30): 触发器日志上线前的历史成交 trigger 为 NULL → legacy
            "buy_trigger_id": _get(r, "buy_trigger_id"),
            "buy_trigger_origin": "trigger" if _get(r, "buy_trigger_id") else "legacy",
            "sell_trigger_id": _get(r, "sell_trigger_id"),
            "sell_trigger_origin": (None if not r["sell_fill_id"]
                                    else ("trigger" if _get(r, "sell_trigger_id") else "legacy")),
        })
    return out


def export_trades(con, recent: int = 200) -> tuple[list[dict], dict]:
    has_fill_trigger = _has_column(con, "sim_trade_fill", "trigger_id")
    has_trigger = _has_table(con, "sim_trade_trigger")
    trigger_col = "f.trigger_id" if has_fill_trigger else "NULL AS trigger_id"
    # 成交口径 6 列(2026-12-05 仿真保真度; 旧库无列 → NULL 导出, 不报错)
    exec_cols = ("execution_mode", "price_source", "price_time", "bar_time",
                 "fill_rule", "feasibility_status")
    exec_select = ", ".join(
        f"f.{c}" if _has_column(con, "sim_trade_fill", c) else f"NULL AS {c}"
        for c in exec_cols)
    rows = con.execute(
        f"""
        SELECT f.fill_id, f.side, f.fill_date, f.price_kind, f.price_raw, f.fill_time,
               f.shares_real, f.status, f.fee_config, f.source, f.created_at,
               {trigger_col}, {exec_select},
               o.order_id, o.signal_id, s.etf_code, s.etf_name, s.signal_date, s.sell_due_date
        FROM v_sim_fill_effective f
        JOIN sim_trade_order o ON o.order_id = f.order_id
        JOIN v_sim_signal_effective s ON s.signal_id = o.signal_id
        JOIN v_sim_signal_executor e ON e.signal_id = s.signal_id
        WHERE f.price_kind <> 'mark'
          -- R4(dual-executor 收敛): 同库 mock+real 两套成交时只列当前 active executor
          -- (v_sim_signal_executor: 有 real 成交即 real, 否则 sim),与持仓视图/汇总同一口径,
          -- 避免同一 signal 在成交列表出现两笔重复买入。
          AND COALESCE(f.executor, 'sim') = e.executor
        ORDER BY f.fill_date DESC, f.created_at DESC
        LIMIT ?
        """, (recent,)).fetchall()
    trigger_ids = sorted({r["trigger_id"] for r in rows if r["trigger_id"]})
    order_ids = sorted({r["order_id"] for r in rows})
    trig_status: dict[str, str] = {}
    trig_counts: dict[str, int] = {}
    legacy_events: dict[str, list[dict]] = {}
    if has_trigger and trigger_ids:
        q = ("SELECT trigger_id, status FROM sim_trade_trigger WHERE trigger_id IN ("
             + ",".join("?" * len(trigger_ids)) + ")")
        trig_status = {r[0]: r[1] for r in con.execute(q, trigger_ids).fetchall()}
    if has_trigger and order_ids:
        # ① 每单触发计数:排除 stage=reconcile(G13 对账差异行不进公开面, 见 nextday_reconcile.py)。
        q = ("SELECT order_id, COUNT(*) FROM sim_trade_trigger WHERE order_id IN ("
             + ",".join("?" * len(order_ids)) + ") AND stage != 'reconcile' GROUP BY order_id")
        trig_counts = {r[0]: int(r[1]) for r in con.execute(q, order_ids).fetchall()}
    legacy_order_ids = sorted({r["order_id"] for r in rows
                               if not r["trigger_id"] and r["order_id"]})
    if legacy_order_ids and _has_table(con, "sim_trade_event"):
        q = ("SELECT order_id, event_type, event_at, payload, note FROM sim_trade_event"
             " WHERE order_id IN (" + ",".join("?" * len(legacy_order_ids)) + ")"
             " ORDER BY event_at DESC")
        for ev in con.execute(q, legacy_order_ids).fetchall():
            bucket = legacy_events.setdefault(ev["order_id"], [])
            if len(bucket) < MAX_LEGACY_EVENTS:
                bucket.append({"event_type": ev["event_type"], "event_at": ev["event_at"],
                               "payload": _scrub(_json_loads(ev["payload"])),
                               "note": _scrub(ev["note"])})
    out = []
    by_price_kind: dict[str, int] = {}
    for r in rows:
        fee, slip, slip_rate = _fee_of(r)
        tid = r["trigger_id"]
        by_price_kind[str(r["price_kind"])] = by_price_kind.get(str(r["price_kind"]), 0) + 1
        item = {
            "fill_id": r["fill_id"], "order_id": r["order_id"], "signal_id": r["signal_id"],
            "side": r["side"], "fill_date": r["fill_date"],
            "price_kind": r["price_kind"], "price": r["price_raw"],
            "fill_time": r["fill_time"],
            # 成交口径 6 列(旧库/历史行 NULL=legacy 开盘价口径, UI 标「开盘价」)
            "execution_mode": r["execution_mode"], "price_source": r["price_source"],
            "price_time": r["price_time"], "bar_time": r["bar_time"],
            "fill_rule": r["fill_rule"], "feasibility_status": r["feasibility_status"],
            "shares": r["shares_real"], "status": r["status"], "source": r["source"],
            "fee": fee, "slippage_est": slip, "slippage_rate": slip_rate,
            "etf_code": r["etf_code"], "etf_name": r["etf_name"],
            "signal_date": r["signal_date"], "sell_due_date": r["sell_due_date"],
            "created_at": r["created_at"],
            # 交易记录 ↔ 触发器双向关联(历史成交 trigger_id=NULL=legacy, 不伪造)
            "trigger_id": tid,
            "trigger_status": trig_status.get(tid) if tid else None,
            "trigger_origin": "trigger" if tid else "legacy",
            "trigger_count": trig_counts.get(r["order_id"], 0),
        }
        if not tid:
            item["legacy_events"] = legacy_events.get(r["order_id"], [])
        out.append(item)
    # total 与上面列表同一口径(active executor), 否则 shown/total 对不上。
    total = con.execute(
        "SELECT COUNT(*) FROM v_sim_fill_effective f"
        " JOIN sim_trade_order o ON o.order_id = f.order_id"
        " JOIN v_sim_signal_executor e ON e.signal_id = o.signal_id"
        " WHERE f.price_kind <> 'mark' AND COALESCE(f.executor,'sim') = e.executor"
    ).fetchone()[0]
    return out, {"shown": len(out), "total": total, "limit": recent,
                "by_price_kind": by_price_kind}


def export_triggers(con, recent: int = 200) -> tuple[list[dict], dict, dict]:
    """触发器日志(近 N 条) + 元信息 + 统计; 旧库无表时返回空态(不报错)。"""
    empty_meta = {"shown": 0, "total": 0, "limit": recent}
    if not _has_table(con, "sim_trade_trigger"):
        return [], empty_meta, {"by_status": {}, "by_executor": {}}
    # ② 公开列表:排除 stage=reconcile(对账差异是私有面, 只留 DB/私有 JSONL)。
    rows = con.execute(
        "SELECT * FROM sim_trade_trigger WHERE stage != 'reconcile'"
        " ORDER BY triggered_at DESC, trigger_id DESC LIMIT ?",
        (recent,)).fetchall()
    # 公开静态产物白名单:原始报文与券商资金账号**显式排除**。即使未来
    # SELECT * 新增列/列顺序变化,也在这里按列名兜底,不依赖 SELECT 列表。
    skip = {"request_payload", "response_payload", "broker_account"}
    out = []
    for r in rows:
        item = {k: r[k] for k in r.keys() if k not in skip}
        item["decision"] = _json_loads(r["decision_json"])
        item["snapshot"] = _json_loads(r["snapshot_json"])
        item.pop("decision_json", None)
        item.pop("snapshot_json", None)
        item["error_detail"] = _scrub(item.get("error_detail"))
        item["note"] = _scrub(item.get("note"))
        item["legacy"] = False
        out.append(item)
    # ③ total / ④ stats 与列表同一口径, 都排除 stage=reconcile。
    total = con.execute(
        "SELECT COUNT(*) FROM sim_trade_trigger WHERE stage != 'reconcile'").fetchone()[0]
    by_status = {r[0]: int(r[1]) for r in con.execute(
        "SELECT status, COUNT(*) FROM sim_trade_trigger WHERE stage != 'reconcile'"
        " GROUP BY status").fetchall()}
    by_executor = {r[0]: int(r[1]) for r in con.execute(
        "SELECT executor, COUNT(*) FROM sim_trade_trigger WHERE stage != 'reconcile'"
        " GROUP BY executor").fetchall()}
    return out, {"shown": len(out), "total": total, "limit": recent}, {
        "by_status": by_status, "by_executor": by_executor}


def export_summary(con, etf_con=None) -> dict:
    out = {}
    for caliber in ("calc", "real"):
        out[caliber] = review_mod.review(con, caliber, "signal", False)
    rows = con.execute("SELECT * FROM v_sim_trade_position").fetchall()
    out["counts"] = {
        "signals": len(rows),
        "closed": sum(1 for r in rows if r["closed"]),
        "open": sum(1 for r in rows if r["buy_fill_id"] and not r["closed"]),
        "no_fill": sum(1 for r in rows if not r["buy_fill_id"]),
    }
    return out


def export_closed_positions(con) -> list[dict]:
    """已平仓逐笔配对明细(admin「总盈亏」弹窗数据, 用户需求 #392: 点总盈亏看逐笔构成)。

    与 export_summary 同源同算式, 保证 Σ逐行 == summary.total_profit 逐位一致:
      - 行集/行序 = sim_trade_review.review 的 counted(include_marks=False 时=closed,
        按 signal_date, etf_code 升序), 每行盈亏 = review 同一函数 _row_profit;
      - 前端弹窗合计直接取 summary.total_profit, 不在前端重算。
    legacy 口径标记与前端 isLegacyFill 同判定(ops.js): 买入成交无 execution_mode 且
    price_kind 为 open/缺省 = 2026-12-03 及以前的开盘价旧口径(台账 L65, 保留不重算)。
    费用 = 该笔买卖两笔 fee_config.real 段费用之和(与 _fee_of 同式; 全缺 → None)。
    """
    rows = con.execute(
        "SELECT * FROM v_sim_trade_position ORDER BY signal_date, etf_code").fetchall()
    closed = [r for r in rows if r["closed"]]
    closed.sort(key=lambda r: (r["signal_date"], r["etf_code"]))
    # 买入/卖出成交的口径与费率按 fill_id 回查(旧库无列 → NULL, 不报错; 同 export_positions 手法)
    sel = ", ".join(
        c if _has_column(con, "sim_trade_fill", c) else f"NULL AS {c}"
        for c in ("price_kind", "execution_mode", "fee_config"))
    fills: dict[str, tuple | None] = {}

    def _fill_ctx(fill_id):
        if not fill_id:
            return None
        if fill_id not in fills:
            row = con.execute(
                f"SELECT {sel} FROM sim_trade_fill WHERE fill_id=?", (fill_id,)).fetchone()
            fills[fill_id] = tuple(row) if row else None
        return fills[fill_id]

    def _real_fee(cfg_raw):
        """fee_config.real 段费用 = gross - net(与 _fee_of 同式); 缺失返回 None。"""
        real = _json_loads(cfg_raw).get("real")
        if not isinstance(real, dict):
            return None
        gross, net = real.get("gross"), real.get("net")
        if gross is None or net is None:
            return None
        return round(float(gross) - float(net), 4)

    out = []
    for r in closed:
        buy = _fill_ctx(r["buy_fill_id"]) or (None, None, None)
        sell = _fill_ctx(r["sell_fill_id"]) or (None, None, None)
        _, buy_mode, buy_cfg = buy
        sell_cfg = sell[2]
        buy_kind = buy[0]
        # legacy 判定只对真实存在的买入成交做(防「无买入成交但 closed」的极端行误标)
        buy_legacy = bool(r["buy_fill_id"]) and not buy_mode and (buy_kind == "open" or not buy_kind)
        fees = [f for f in (_real_fee(buy_cfg), _real_fee(sell_cfg)) if f is not None]
        out.append({
            "etf_code": r["etf_code"], "etf_name": r["etf_name"],
            "signal_date": r["signal_date"], "exec_date": r["exec_date"],
            "amount": float(r["amount"] or 10000),
            "buy_date": r["buy_fill_date"], "buy_price": r["buy_price_raw"],
            "buy_price_kind": buy_kind, "buy_execution_mode": buy_mode,
            "buy_legacy": buy_legacy,
            "sell_date": r["sell_fill_date"], "sell_price": r["sell_price_raw"],
            "shares": r["buy_shares_real"],
            # 逐行盈亏 = review 同一函数同序累计 ⇒ Σ == summary.total_profit 逐位一致
            "profit_calc": review_mod._row_profit(r, "calc"),
            "profit_real": review_mod._row_profit(r, "real"),
            "fee_real": round(sum(fees), 4) if fees else None,
        })
    return out


def export_backfill(path: str | Path | None) -> dict:
    if not path:
        return {"available": False, "reason": "未配置回填对照库(--backfill-db)"}
    p = Path(path)
    if not p.exists():
        return {"available": False, "reason": "回填对照库不存在: " + p.name}
    con = db.connect(p)
    try:
        return {
            "available": True, "db": p.name,
            "note": "K=1 页面卡口径(含未平仓估值标记), 与 live 账本分开计算",
            "calc": review_mod.review(con, "calc", "signal", True),
            "real": review_mod.review(con, "real", "signal", True),
        }
    finally:
        con.close()


def export_runs(con, log_dir: str | Path | None) -> list[dict]:
    """最近 3 个业务日的四阶段运行状态: 账本 trigger_run 事件 + 每日 JSONL 日志。"""
    by_date: dict[str, dict] = {}

    def slot(date: str, stage: str) -> dict:
        return by_date.setdefault(date, {}).setdefault(stage, {
            "stage": stage, "ran": False, "inserted": None, "ignored": None,
            "stats": None, "source": None, "at": None})

    rows = con.execute(
        "SELECT event_at, payload FROM sim_trade_event WHERE event_type='trigger_run' "
        "ORDER BY event_at DESC LIMIT 40").fetchall()
    for r in rows:
        payload = _json_loads(r["payload"])
        stage = payload.get("stage")
        if stage not in STAGES:
            continue
        date = payload.get("signal_date") or payload.get("date") or str(r["event_at"])[:10].replace("-", "")
        date = str(date)
        if len(date) != 8 or not date.isdigit():
            continue
        s = slot(date, stage)
        if s["ran"]:
            continue
        s.update({
            "ran": True, "at": r["event_at"], "source": "event", "stats": payload,
            "inserted": payload.get("inserted", payload.get("signals")),
            "ignored": payload.get("ignored"),
        })

    if log_dir and Path(log_dir).is_dir():
        files = sorted(Path(log_dir).glob("sim_trade_run_*.jsonl"), reverse=True)[:MAX_RUN_DAYS]
        for fp in files:
            date = fp.stem.replace("sim_trade_run_", "")
            if len(date) != 8 or not date.isdigit():
                continue
            try:
                lines = fp.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for line in lines:
                try:
                    payload = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(payload, dict):
                    continue
                stage = payload.get("stage")
                if stage not in STAGES:
                    continue
                s = slot(date, stage)
                if s["ran"] and s["source"] == "event":
                    continue
                s.update({
                    "ran": True, "at": payload.get("at") or payload.get("frozen_at") or s["at"],
                    "source": "log", "stats": payload,
                    "inserted": payload.get("inserted", payload.get("signals")),
                    "ignored": payload.get("ignored"),
                })

    # 只保留最近 3 个有记录的业务日(按日期倒序), 缺阶段补 ran=false 占位
    dates = sorted(by_date.keys(), reverse=True)[:MAX_RUN_DAYS]
    out = []
    for date in dates:
        stages = [by_date[date].get(st, {"stage": st, "ran": False, "inserted": None,
                                         "ignored": None, "stats": None, "source": None, "at": None})
                  for st in STAGES]
        out.append({"date": date, "stages": stages})
    return out


def build_payload(db_path: str, out_path: str, backfill_db=None,
                  log_dir=None, etf_db=None, recent: int = 200,
                  trigger_recent: int = 200) -> dict:
    payload = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        # 公开 /data/ 链路: 只写库文件名, 不泄服务器绝对路径(审查缺陷 D6)
        "source": {"db": Path(db_path).name, "db_exists": Path(db_path).exists(),
                   "status": "ok", "note": None},
        "positions": [], "trades": [], "closed_positions": [],
        "trade_meta": {"shown": 0, "total": 0, "limit": recent, "by_price_kind": {}},
        "triggers": [], "trigger_meta": {"shown": 0, "total": 0, "limit": trigger_recent},
        "trigger_stats": {"by_status": {}, "by_executor": {}},
        "summary": None, "backfill": {"available": False, "reason": "未配置"},
        "runs": [],
    }
    if not Path(db_path).exists():
        payload["source"].update({"status": "missing", "note": "账本尚未建立, 等待首个触发器运行"})
        payload["backfill"] = export_backfill(backfill_db)
        return payload
    try:
        con = db.connect(db_path)
    except sqlite3.Error as exc:
        payload["source"].update({"status": "error", "note": "账本无法打开: " + str(exc)})
        payload["backfill"] = export_backfill(backfill_db)
        return payload
    etf_con = None
    if etf_db and Path(etf_db).exists():
        try:
            etf_con = sqlite3.connect("file:" + str(etf_db) + "?mode=ro", uri=True)
        except sqlite3.Error:
            etf_con = None
    try:
        try:
            payload["positions"] = export_positions(con, etf_con)
            payload["trades"], payload["trade_meta"] = export_trades(con, recent)
            payload["triggers"], payload["trigger_meta"], payload["trigger_stats"] = \
                export_triggers(con, trigger_recent)
            payload["summary"] = export_summary(con, etf_con)
            payload["closed_positions"] = export_closed_positions(con)
            payload["runs"] = export_runs(con, log_dir)
        except sqlite3.Error as exc:
            msg = str(exc)
            # 空库/未初始化库 -> empty(等待首个触发器); 损坏/无法读取 -> error(不能伪装成「等数据」)。
            if "no such table" in msg or "no such view" in msg:
                payload["source"].update({"status": "empty", "note": "账本尚未初始化: " + msg})
            else:
                payload["source"].update({"status": "error", "note": "账本无法读取: " + msg})
    finally:
        con.close()
        if etf_con is not None:
            etf_con.close()
    payload["backfill"] = export_backfill(backfill_db)
    return payload


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="导出模拟交易账本 -> static-site/data/simtrade.json")
    ap.add_argument("--db", default=str(ROOT / "data" / "sim_trade.db"))
    ap.add_argument("--out", default=str(ROOT / "static-site" / "data" / "simtrade.json"))
    ap.add_argument("--backfill-db", default=None)
    ap.add_argument("--etf-db", default=None,
                    help="etf_daily 库(取未平仓最新价); 不传则不取价(最新价为空), 不做隐式路径回退")
    ap.add_argument("--log-dir", default=str(ROOT / "data" / "logs"))
    ap.add_argument("--recent", type=int, default=200)
    ap.add_argument("--trigger-recent", type=int, default=200,
                    help="触发器日志导出条数(默认 200; 公开 JSON 体积上限)")
    args = ap.parse_args(argv)

    payload = build_payload(args.db, args.out, args.backfill_db,
                            args.log_dir, args.etf_db, args.recent, args.trigger_recent)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    from util_atomic import atomic_write_json  # 与 export.py 同一原子写实现(同目录 fsync+replace)
    atomic_write_json(out_path, payload, indent=1)
    print(json.dumps({
        "out": str(out_path), "status": payload["source"]["status"],
        "positions": len(payload["positions"]), "trades": payload["trade_meta"]["shown"],
        "closed_positions": len(payload["closed_positions"]),
        "triggers": payload["trigger_meta"]["shown"], "runs": len(payload["runs"]),
    }, ensure_ascii=False))
    # 退出码语义(审查缺陷 D5): 只有 error(账本损坏/读取失败)非零, 让发布脚本/systemd
    # 记 failed 并触发告警; missing(库还没建, 首跑前正常)与 empty(库已建未初始化)
    # 仍是正常空态 → 0, 否则首跑前每天报假失败。
    return 2 if payload["source"]["status"] == "error" else 0


if __name__ == "__main__":
    sys.exit(main())
