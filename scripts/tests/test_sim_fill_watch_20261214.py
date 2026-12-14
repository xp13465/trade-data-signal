# -*- coding: utf-8 -*-
"""仿真交易成交看门狗单测(2026-12-14, #391 任务书验收 2)。

任务书四条必测:
  ① 空库零输出(无新成交 → exit 0, 零告警)
  ② 新 buy fill 触发一封 + 水位推进
  ③ 同一 fill 重复跑不重发
  ④ 状态文件旧格式 → 降级一次告警后自愈(L60: 稳定 key + 不重复轰炸)

附加覆盖(边界维度):
  ⑤ 状态文件缺失(首次部署)→ 一次 missing 告警 + 自愈重写
  ⑥ notify 发送失败 → rc4 且水位不推进, 下轮重试成功
  ⑦ DB 缺失 → rc2 + 稳定键告警一次(L60 无法判定分支)
  ⑧ 单轮上限: 超出部分下轮接着发(水位只推进到最后成功笔)
  ⑩ 水位回退守卫(2026-12-14 审查返修 D1): 水位>db_max ⇒ 一条回退告警+水位重置
     db_max + 后续新成交正常报; ⑩b 回退告警失败 rc3 且重置仍先行
  ⑪ side 非常规值渲染「未知(side=值)」(schema CHECK 拦入库, 渲染层纯函数直测)

测试纪律: 临时 DB(sim_trade_db.init_db, 全新库不碰生产, L50) + `_notify` 打桩
(禁真发邮件, L48) + `--now` 冻结运行时(L51 家族: 不依赖真实 today/now)。
"""
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import sim_trade_db as stdb  # noqa: E402  单一事实源建库(复用 SCHEMA, 不另造第三份)
import check_sim_trade_fills as w  # noqa: E402

NOW = "2026-12-14T12:00:00"


class _NotifyRecorder:
    """_notify 桩: 记录 (subject, body, dedup_key), 可控返回值(禁真发, L48)。"""

    def __init__(self, returns=True):
        self.calls = []
        self.returns = returns

    def __call__(self, repo, subject, body, dedup_key, dedup_window):
        self.calls.append({"subject": subject, "body": body,
                           "key": dedup_key, "window": dedup_window})
        return self.returns


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """临时库 + 临时状态 + 打桩 _notify; 返回 (paths, recorder, runner)。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    db = repo / "data" / "sim_trade.db"
    stdb.init_db(db)
    state = repo / "data" / "alerts" / "sim_fill_watch_state.json"
    rec = _NotifyRecorder()
    monkeypatch.setattr(w, "_notify", rec)

    def run(*, state_file=None, db_path=None, max_fills=None):
        argv = ["--repo", str(repo), "--now", NOW,
                "--db", str(db_path or db),
                "--state-file", str(state_file or state)]
        if max_fills is not None:
            argv += ["--max-fills", str(max_fills)]
        return w.main(argv)

    class E:
        pass
    e = E()
    e.repo, e.db, e.state, e.rec, e.run = repo, db, state, rec, run
    return e


def _write_state(state: Path, watermark: int):
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"version": 1, "watermark_rowid": watermark,
                                 "last_fill_id": None, "last_check_at": NOW}), encoding="utf-8")


def _insert_fill(con, *, side="buy", etf_code="159103", price=0.617, shares=10000.0,
                 fill_date="20261214", price_kind="close"):
    n = con.execute("SELECT COUNT(*) FROM sim_trade_fill").fetchone()[0] + 1
    tag = str(n).zfill(8)
    # 信号 → 订单 → 成交三表链(FK 全开, 单一事实源 schema)
    con.execute(
        "INSERT INTO sim_trade_signal(signal_id, signal_date, exec_date, sell_due_date,"
        " index_id, etf_code, source, frozen_at, trigger_source, created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?)",
        ("sig" + tag, "20261213", "20261214", "20261224", "index" + tag, etf_code,
         "replay", NOW, "test", NOW))
    con.execute(
        "INSERT INTO sim_trade_order(order_id, signal_id, side, action, etf_code,"
        " qty_plan, price_type, intended_at, triggered_at, trigger_source,"
        " initial_status, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        ("ord" + tag, "sig" + tag, side, "open", etf_code, shares, "market",
         "09:30", NOW, "test", "filled", NOW))
    cur = con.execute(
        "INSERT INTO sim_trade_fill(fill_id, order_id, side, fill_date, price_kind,"
        " price_raw, shares_real, source, created_at, status)"
        " VALUES(?,?,?,?,?,?,?,?,?,?)",
        ("f" + tag, "ord" + tag, side, fill_date, price_kind, price, shares,
         "realtime", NOW, "confirmed"))
    rowid = cur.lastrowid
    con.commit()
    return rowid


# ① 空库零输出(核心目的)
def test_empty_db_silent(env):
    _write_state(env.state, 0)
    rc = env.run()
    assert rc == 0
    assert env.rec.calls == []


# ② 新 buy fill → 一封 + 水位推进
def test_new_buy_fill_notifies_and_advances_watermark(env):
    _write_state(env.state, 0)
    con = stdb.connect(env.db)
    rowid = _insert_fill(con)
    con.close()
    rc = env.run()
    assert rc == 0
    assert len(env.rec.calls) == 1
    call = env.rec.calls[0]
    assert call["key"] == "sim_fill_notify|f00000001"
    assert call["window"] == w.FILL_DEDUP_WINDOW
    assert "买入" in call["subject"] and "159103" in call["subject"]
    for field in ("买入", "159103", "0.617", "10000", "20261214", "close"):
        assert str(field) in call["body"], f"正文缺 {field}"
    assert json.loads(env.state.read_text())["watermark_rowid"] == rowid


# ③ 同一 fill 重复跑不重发
def test_same_fill_rerun_no_resend(env):
    _write_state(env.state, 0)
    con = stdb.connect(env.db)
    _insert_fill(con)
    con.close()
    assert env.run() == 0
    n = len(env.rec.calls)
    assert env.run() == 0
    assert len(env.rec.calls) == n == 1


# ④ 状态旧格式 → 一次格式告警 + 自愈(L60 全四条)
def test_old_format_state_alerts_once_then_heals(env):
    env.state.parent.mkdir(parents=True, exist_ok=True)
    env.state.write_text(json.dumps({"foo": 1}), encoding="utf-8")  # 旧格式
    con = stdb.connect(env.db)
    _insert_fill(con)  # 库里已有一笔: 基线自愈应吞掉(重置点之前不补报)
    con.close()
    rc = env.run()
    assert rc == 0
    fmt = [c for c in env.rec.calls if c["key"].startswith("sim_fill_watch_state|")]
    assert len(fmt) == 1 and fmt[0]["key"] == "sim_fill_watch_state|bad_format"
    assert "期望格式" in fmt[0]["body"] and "watermark_rowid" in fmt[0]["body"]  # 写明缺什么
    # 自愈重写 + 只吞不报(旧水位无法确认, 从当前 max 起算)
    st = json.loads(env.state.read_text())
    assert st["watermark_rowid"] >= 1
    fills = [c for c in env.rec.calls if c["key"].startswith("sim_fill_notify|")]
    assert fills == []
    # 第二轮: 状态已合法 → 无告警无通知
    assert env.run() == 0
    assert len(env.rec.calls) == 1


# ⑤ 状态缺失(首次部署)→ 一次 missing 告警 + 自愈
def test_missing_state_one_alert_then_heals(env):
    con = stdb.connect(env.db)
    _insert_fill(con)
    con.close()
    rc = env.run()
    assert rc == 0
    assert [c["key"] for c in env.rec.calls] == ["sim_fill_watch_state|missing"]
    assert json.loads(env.state.read_text())["version"] == 1


# ⑥ notify 失败 → rc4 水位不推进, 下轮重试成功
def test_notify_failure_rc4_then_retry(env):
    _write_state(env.state, 0)
    con = stdb.connect(env.db)
    rowid = _insert_fill(con)
    con.close()
    env.rec.returns = False
    assert env.run() == 4
    assert json.loads(env.state.read_text())["watermark_rowid"] == 0  # 未推进
    env.rec.returns = True
    assert env.run() == 0
    assert json.loads(env.state.read_text())["watermark_rowid"] == rowid


# ⑦ DB 缺失 → rc2 + 稳定键告警一次(L60 无法判定分支)
def test_db_missing_rc2_stable_key(env):
    _write_state(env.state, 0)
    rc = env.run(db_path=env.repo / "data" / "nope.db")
    assert rc == 2
    assert [c["key"] for c in env.rec.calls] == ["sim_fill_watch_db|unobservable"]
    assert "sim_trade.db" in env.rec.calls[0]["body"]


# ⑧ 单轮上限: 溢出下轮接着发
def test_max_fills_cap_spills_to_next_run(env):
    _write_state(env.state, 0)
    con = stdb.connect(env.db)
    r1 = _insert_fill(con, side="buy")
    r2 = _insert_fill(con, side="sell", etf_code="159795", price=0.734, shares=13200.0)
    con.close()
    assert env.run(max_fills=1) == 0
    assert len(env.rec.calls) == 1 and "买入" in env.rec.calls[0]["subject"]
    assert json.loads(env.state.read_text())["watermark_rowid"] == r1
    assert env.run(max_fills=1) == 0
    assert len(env.rec.calls) == 2 and "卖出" in env.rec.calls[1]["subject"]
    assert json.loads(env.state.read_text())["watermark_rowid"] == r2


# ⑨ 去重键/水位双层: fill_id 进键(不同 fill 不互斥)
def test_dedup_key_contains_fill_id(env):
    _write_state(env.state, 0)
    con = stdb.connect(env.db)
    _insert_fill(con)
    _insert_fill(con, side="sell")
    con.close()
    assert env.run() == 0
    keys = [c["key"] for c in env.rec.calls]
    assert keys == ["sim_fill_notify|f00000001", "sim_fill_notify|f00000002"]


# ⑩ 水位回退守卫(2026-12-14 审查返修 D1): DB 从备份恢复/回滚后 max(rowid) 低于
#    水位 ⇒ 不静默漏报: 一条回退告警(稳定键含旧水位)+ 水位重置 db_max + 新成交正常报
def test_watermark_regression_alerts_rebases_and_notifies_new(env):
    con = stdb.connect(env.db)
    for _ in range(5):
        _insert_fill(con)   # rowid 1..5, db_max=5
    con.close()
    _write_state(env.state, 10)  # 水位虚高(模拟 DB 从备份恢复/回滚)
    assert env.run() == 0
    regress = [c for c in env.rec.calls if c["key"].startswith("sim_fill_watch_regress|")]
    assert len(regress) == 1 and regress[0]["key"] == "sim_fill_watch_regress|10"
    assert regress[0]["window"] == w.FORMAT_ALERT_DEDUP_WINDOW
    assert "水位回退" in regress[0]["subject"] and "10" in regress[0]["body"]
    # 重置点之前的行(≤5)不补报(诚实降级, 与格式自愈同口径)
    assert [c for c in env.rec.calls if c["key"].startswith("sim_fill_notify|")] == []
    assert json.loads(env.state.read_text())["watermark_rowid"] == 5
    # 后续新 fill 正常报(回滚后现状重新拉平, 不吞新成交)
    con = stdb.connect(env.db)
    r6 = _insert_fill(con)
    con.close()
    assert env.run() == 0
    fills = [c for c in env.rec.calls if c["key"].startswith("sim_fill_notify|")]
    assert len(fills) == 1 and fills[0]["key"] == "sim_fill_notify|f00000006"
    assert json.loads(env.state.read_text())["watermark_rowid"] == r6


# ⑩b 回退告警发送失败 → rc3(fail-visible)且水位重置仍完成(防吞新成交优先于告警送达)
def test_watermark_regression_notify_failure_rc3(env):
    con = stdb.connect(env.db)
    _insert_fill(con)       # db_max=1
    con.close()
    _write_state(env.state, 7)
    env.rec.returns = False
    assert env.run() == 3
    assert json.loads(env.state.read_text())["watermark_rowid"] == 1  # 重置已先行


# ⑪ side 非常规值渲染为「未知(side=值)」不冒充卖出(2026-12-14 审查返修小修 4)。
#     schema 层 CHECK(side IN ('buy','sell')) 已拦非法值入库, 故渲染层用纯函数直测
#     (防御形态: schema 若放开/手写库不崩, 显示不误导)。
def test_unknown_side_rendered_as_unknown():
    fill = {"side": "swap", "etf_code": "159103", "price_raw": 0.617,
            "shares_real": 10000.0, "fill_date": "20261214", "fill_time": None,
            "price_kind": "close", "price_source": "realtime",
            "status": "confirmed", "fill_id": "funknown"}
    assert "未知(side=swap)" in w.fill_subject(fill)
    assert "未知(side=swap)" in w.fill_body(fill, NOW)
    assert "卖出" not in w.fill_subject(fill)
    assert w._side_cn("buy") == "买入" and w._side_cn("sell") == "卖出"
