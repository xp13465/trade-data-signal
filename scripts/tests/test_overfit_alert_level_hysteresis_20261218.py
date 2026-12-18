"""overfit_high 告警分级 + 象限小样本滞回(2026-12-18 任务#396) — 锁死行为契约。

背景(12-15 诊断): rating_high 象限近窗样本 0↔84 摆动让 d4/综合分 58↔60 跨黄线, 12-07/11/15 三连
D4=100 与 12-08/09/10/14 两连 58 分交替, 属机制性抖动非新事件。用户拍板方案 A:
  ② overfit_high 告警分级: 触发条件不变(>=60), 60~73 = WARN 提醒级, >=74 = SEVERE 严重级
     (10-22 曾 74 分真红区, 必须照报);
  ③ 象限小样本滞回: 近窗样本 <20(与 degraded 判定门槛同口径)沿用上次判定(持久化=上次产物的
     quadrant_health), 样本恢复 >=20 照常重算; d4/综合分随之消抖。

本套件直接 import 生产模块(顶层已为纯解析, import 零副作用, #138 修复后形态);
REPO 以 setdefault 钉到本仓根, 避免多树环境下 pick_repo 歧义。
时间口径: 被测函数(evaluate_alerts/_mk_alert/calc_quadrant_health/calc_d4_quadrant/deliver_alerts)
**均不取 today()/now()**, 日期全部字面量注入 → 天然隔天绿(无时敏依赖, L51)。
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("REPO", str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import overfit_monitor as om  # noqa: E402

DATE = "20261218"


def _mk_alert_by_score(score):
    """直调 _mk_alert 取 overfit_high 告警(assessment 为完整四维形态)。"""
    risk, assessment = om.compute_risk(score, score, score, score, as_of=DATE)
    return om._mk_alert("overfit_high", risk, DATE, assessment=assessment)


def _quad_trades(rating_high_old_dates, rating_high_recent=None, sig_main_dates=()):
    """构造 trades_by_date fixture。

    - rating_high_old_dates: rating_high 的全史交易日期(近窗外, 复现「近窗样本 0」摆动侧)
    - rating_high_recent: 近窗内的 rating_high 交易 [(date, return_pct), ...](复现样本恢复侧)
    - sig_main_dates: 另一象限的日期(垫高日期基数, 把 rating_high 旧日期推出近 60 日窗)
    """
    trades = {}
    for d in rating_high_old_dates:
        # 每日期 9 笔全赢 → 全史预期高; 3 个日期共 27 笔(n>=20 进 scored)
        trades[d] = [{"quad": "rating_high", "mode": "G", "return_pct": 1.0,
                      "signal": "buy", "index_id": f"rh_{d}_{i}", "rating": "mid"} for i in range(9)]
    for d in sig_main_dates:
        trades[d] = [{"quad": "sig_main", "mode": "G", "return_pct": 1.0,
                      "signal": "buy", "index_id": f"sm_{d}", "rating": "mid"}]
    for d, ret in (rating_high_recent or []):
        trades.setdefault(d, []).append(
            {"quad": "rating_high", "mode": "G", "return_pct": ret,
             "signal": "buy", "index_id": f"rh_r_{d}", "rating": "mid"})
    return trades


def _prev(degraded=True):
    """上次运行留下的 rating_high 判定(滞回输入, 形态=产物 quadrant_health[q])。"""
    return {"rating_high": {"n": 27, "win_rate": 100.0, "last_n": 27, "last_win_rate": 40.0,
                            "backtest_exp": 100.0, "degraded": degraded}}


# ── 修法②: 告警分级 ──────────────────────────────────────────────────────────

def test_overfit_high_level_split_60_73_warn_74_severe():
    """60/73 → WARN; 74 → SEVERE; 59 → 不触发。触发条件仍 >=60。"""
    for score in (59, 60, 73, 74):
        alerts = om.evaluate_alerts(score, [], score, score, score, score, DATE)
        hits = [a for a in alerts if a["type"] == "overfit_high"]
        if score < 60:
            assert not hits, f"{score} 分不应触发 overfit_high"
        else:
            assert len(hits) == 1
            expect = "SEVERE" if score >= 74 else "WARN"
            assert hits[0]["level"] == expect, f"{score} 分级别应为 {expect}"
            assert f"级别 {expect}" in hits[0]["body"]


def test_overfit_high_severe_at_registered_in_rules_desc():
    """阈值/文案同居 ALERT_RULES(单一事实源): desc 必须同时写明 >=60 与 74 分级。"""
    rule = om.ALERT_RULES["overfit_high"]
    assert rule["severe_at"] == 74
    assert ">=60" in rule["desc"] and "74" in rule["desc"]
    assert "WARN" in rule["desc"] and "SEVERE" in rule["desc"]


def test_trigger_threshold_source_shape_frozen():
    """触发条件 >=60 内联在 evaluate_alerts, 源码形状守卫防顺手改动(L52 同族)。"""
    src = (ROOT / "scripts" / "overfit_monitor.py").read_text(encoding="utf-8")
    assert "risk_score is not None and risk_score >= 60:" in src


def test_discriminator_severe_threshold_is_live(monkeypatch):
    """判别力负控: 把 severe_at 改坏(模拟生产逻辑被改坏)后, 74 分降级为 WARN ——
    证明上方「74 → SEVERE」断言依赖真实分级逻辑, 不是恒真。"""
    monkeypatch.setitem(om.ALERT_RULES["overfit_high"], "severe_at", 999)
    alert = _mk_alert_by_score(74)
    assert alert["level"] == "WARN", "severe_at 被改坏时 74 分只应到 WARN(与主用例形成对照)"


def test_deliver_alerts_dedup_key_split_by_level(monkeypatch):
    """SEVERE 走独立 dedup 键: WARN 已发后次日升 74 不被 23h 同键窗口吞掉真红区;
    SEVERE 键须同步登记 alert_noise_count.OVERFIT_MODEL_KEYS(§22 登记点)。"""
    captured = []

    def fake_send(subject, body, level="WARN", dry_run=False, dedup_key=None):
        captured.append((level, dedup_key))
        return "sent", None

    monkeypatch.setattr(om, "send_notify", fake_send)
    om.deliver_alerts([
        {"type": "overfit_high", "level": "WARN", "subject": "s", "body": "b"},
        {"type": "overfit_high", "level": "SEVERE", "subject": "s", "body": "b"},
    ], dry_run=False)
    assert captured == [("WARN", "overfit_overfit_high"), ("SEVERE", "overfit_overfit_high_severe")]
    # 登记面同步: alert_noise_count 的业务人群键集必须收录 SEVERE 键
    sys.path.insert(0, str(ROOT / "scripts"))
    import alert_noise_count as anc  # noqa: E402
    assert "overfit_overfit_high_severe" in anc.OVERFIT_MODEL_KEYS


# ── 修法③: 象限小样本滞回 ─────────────────────────────────────────────────────

OLD = ["20260001", "20260002", "20260003"]                     # rating_high 全史(近窗外)
PAD = [f"20260{n:03d}" for n in range(4, 65)]                  # 61 个 sig_main 日期垫高日期基数


def _fixture(recent=None):
    return _quad_trades(OLD, rating_high_recent=recent, sig_main_dates=PAD)


def test_quadrant_small_sample_carries_prev_verdict():
    """近窗样本 0 + 上次判定 degraded=True → 沿用 True(不摆回 None); 对照组无 prev 时维持 None。"""
    trades = _fixture()
    health = om.calc_quadrant_health(trades, 60, _prev(degraded=True))
    assert health["rating_high"]["degraded"] is True
    assert health["rating_high"]["degraded_carry"] is True
    assert health["rating_high"]["last_n"] == 0          # 诚实: 本次确实无近窗样本
    assert "degraded_carry" not in health["sig_main"]    # 样本足够的象限不受滞回影响
    # 判别力对照(等效于删掉滞回逻辑的负控): 同输入不带 prev → 维持现状 None
    health_no_prev = om.calc_quadrant_health(trades, 60)
    assert health_no_prev["rating_high"]["degraded"] is None
    assert "degraded_carry" not in health_no_prev["rating_high"]


def test_quadrant_prev_missing_or_none_verdict_keeps_current_behavior():
    """首跑/旧 JSON 无上次记录(prev=None 或该象限上次无判定)→ 保持现状 degraded=None。"""
    trades = _fixture()
    assert om.calc_quadrant_health(trades, 60, None)["rating_high"]["degraded"] is None
    prev_no_verdict = {"rating_high": {"degraded": None, "n": 27}}
    assert om.calc_quadrant_health(trades, 60, prev_no_verdict)["rating_high"]["degraded"] is None


def test_quadrant_sample_recovered_recomputes_normally():
    """样本恢复 >=20 → 照常重算, 滞回让位(高胜率恢复 → degraded=False; 低胜率 → 真退化 True)。"""
    recent_ok = [(PAD[-1], 1.0)] * 20                     # 近窗内(末日期)20 笔全赢 → 非退化
    health = om.calc_quadrant_health(_fixture(recent_ok), 60, _prev(degraded=True))
    assert health["rating_high"]["degraded"] is False
    assert "degraded_carry" not in health["rating_high"]
    recent_bad = [(PAD[-1], -1.0)] * 20                   # 近窗 20 笔全输 → 真退化(重算非沿用)
    health = om.calc_quadrant_health(_fixture(recent_bad), 60, _prev(degraded=False))
    assert health["rating_high"]["degraded"] is True
    assert "degraded_carry" not in health["rating_high"]


def test_d4_and_composite_stabilized_by_hysteresis():
    """d4 消抖: 无 prev 时该象限退出 scored(d4=0), 带 prev 沿用判定计入(d4=50);
    综合分(含 d4 权重 0.15)随之不再 0↔15 摆动。"""
    trades = _fixture()
    d4_no_prev = om.calc_d4_quadrant(trades, 60)
    d4_carried = om.calc_d4_quadrant(trades, 60, _prev(degraded=True))
    assert d4_no_prev == 0
    assert d4_carried == 50                               # 退化 1 象限 / 可判 2 象限(sig_main=False)
    risk_no_prev, _ = om.compute_risk(10, 90, 90, d4_no_prev)
    risk_carried, _ = om.compute_risk(10, 90, 90, d4_carried)
    assert risk_carried - risk_no_prev == round(0.15 * (50 - 0))  # 7.5pp 摆动被滞回消除
