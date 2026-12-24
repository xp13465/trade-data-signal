# -*- coding: utf-8 -*-
"""#428 两处改动前既有残留收口用例(2026-12-24 实施, 先写用例后改码 §5.7; #422 增量审查上报)。

① `--repair-backfill` 手工模式空卖出日守卫: `_backfill_historical_groups` 在 repair 模式豁免
   「已到期组跳过」时, 旧实现把日历算不出 D+10 卖出日的组照样写 seq5(sell_date 空/None),
   下游 nextday_exec `sell_date or date` 回退会把买入日当卖出到期日。现要求: 算不出 → 跳过该组
   + log, 不写 seq5 空卖出日; 手工模式不阻断整轮, 其余组照常修。
② 迁移到期门槛: `_backfill_missing_seqs` 旧实现只挡「算不出」, 不挡「已到期」—— 日历补齐后
   会给早已到期的旧组补出「待执行」过期卖出行。现要求: sell_date 早于运行日 → 跳过 + log;
   sell_date == 运行日(边界)照常补; 运行日取显式注入值, 禁时敏(L51)。

零时敏(L51): 日历 / now / 运行日全部显式注入, 不读生产文件、不连真实 DB、不调 date.today()。
"""
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import nextday_plan_generator as m  # noqa: E402

# 2026 日历截断在 20261231(2027 日历缺失, 事故态同 2026-12-23)
TRUNC_2026 = [
    "20261201", "20261202", "20261203", "20261204", "20261207", "20261208",
    "20261209", "20261210", "20261211", "20261214", "20261215", "20261216",
    "20261217", "20261218", "20261221", "20261222", "20261223", "20261224",
    "20261225", "20261228", "20261229", "20261230", "20261231",
]
CAL_FULL = TRUNC_2026 + [
    "20270104", "20270105", "20270106", "20270107", "20270108",
    "20270111", "20270112", "20270113", "20270114", "20270115",
]
RUN_DAY = "20261224"


def _seq1(date, code, name="组", price=1.0, ts=70.0, backfilled=False):
    row = {"date": date, "seq": 1, "etf_code": code, "etf_name": name,
           "order_price": price, "amount": 10000, "signal": "buy", "track_score": ts}
    if backfilled:
        row["backfilled"] = True
    return row


# ───────────────────────── ① repair 模式空卖出日守卫 ─────────────────────────

@pytest.mark.parametrize("frozen_today", ["20000101", "20990101"])
def test_repair_backfill_skips_uncomputable_sell_date_but_fixes_other_groups(monkeypatch, frozen_today):
    """repair 模式 + 截断日历: 算不出 D+10 的组整组跳过(不写空卖出行) + log 可查; 其余组照常修。

    判别力: 若回退旧行为(repair 豁免吞掉空卖出日分支), AAA 组会被补出 seq2/3/5 三行,
    下面 `aaa == []` 与「无空 sell_date」断言必红。
    零时敏(L51): `_idempotency_check` 内部 `_today()` 冻结到过去/未来两端同日跑, 结论必须一致。
    """
    monkeypatch.setattr(m, "_today", lambda: frozen_today)
    logs = []
    monkeypatch.setattr(m, "log", lambda msg: logs.append(str(msg)))
    steps_doc = {"steps": [
        # 既有 backfilled 行(执行日 20261214, 旧码 OLD): 用于把 signal 日 20261211 拉进 repair 重演窗口
        _seq1("20261214", "OLD", "旧码", ts=1.0, backfilled=True),
    ]}

    def fake_plan(conn, cfg, db, trade_dates, Tb, fr, ss, s06, **kw):
        if str(Tb) == "20261211":   # 信号日 20261211 → 第 10 个交易日 20261225(可算)
            return [{"etf_code": "BBB", "etf_name": "前组", "prev_close": 2.0, "amount": 10000,
                     "signal": "buy", "track_score": 70.0,
                     "signal_date": "20261211", "buy_date": "20261214"}]
        if str(Tb) == "20261222":   # 信号日 20261222 → 日历只剩 7 个交易日, 算不出 D+10
            return [{"etf_code": "AAA", "etf_name": "末组", "prev_close": 1.0, "amount": 10000,
                     "signal": "buy", "track_score": 80.0,
                     "signal_date": "20261222", "buy_date": "20261223"}]
        return []

    monkeypatch.setattr(m, "_build_plan_for_day", fake_plan)
    changed = m._backfill_historical_groups(
        None, {}, None, TRUNC_2026, "20261231", None, None, None, steps_doc,
        "2026-12-24 22:30:00", repair_backfill=True)

    assert changed is True
    aaa = [s for s in steps_doc["steps"] if s.get("etf_code") == "AAA"]
    assert aaa == [], "repair 模式下算不出卖出日的组必须整组跳过, 不得写任何行"
    assert not any(s.get("seq") == 5 and not str(s.get("sell_date") or "")
                   for s in steps_doc["steps"]), "任何 seq5 都不得出现空/None 卖出日"
    bbb = [s for s in steps_doc["steps"] if s.get("etf_code") == "BBB"]
    assert sorted(s["seq"] for s in bbb) == [1, 2, 3, 5], "其余可算组必须照常修复替换"
    assert [s["sell_date"] for s in bbb if s["seq"] == 5] == ["20261225"]
    assert any("20261223" in x and "算不出 D+10 卖出日" in x for x in logs), \
        f"跳过必须留 log 可查; logs={logs}"


# ───────────────────────── ② 迁移到期门槛 ─────────────────────────

def test_migration_skips_expired_group_keeps_boundary_and_fresh(monkeypatch):
    """迁移: 卖出日早于运行日 → 跳过不补; == 运行日(边界)→ 照补; > 运行日 → 照补。"""
    logs = []
    monkeypatch.setattr(m, "log", lambda msg: logs.append(str(msg)))
    steps = [
        _seq1("20261201", "EXP", "过期组"),   # 卖出日(第 9 个>买入日)=20261214 < 20261224 → 跳过
        _seq1("20261211", "BND", "边界组"),   # 卖出日=20261224 == 运行日 → 照补
        _seq1("20261221", "NEW", "新组"),     # 卖出日=20270104 > 运行日 → 照补
    ]
    changed = m._backfill_missing_seqs(steps, CAL_FULL, "2026-12-24 22:30:00", run_date=RUN_DAY)

    assert changed is True
    exp = [s for s in steps if s["etf_code"] == "EXP"]
    assert len(exp) == 1, "已到期组不得补出过期卖出行(旧行为会补出 seq2/3/5 三行)"
    assert any("EXP" in x and "已到期" in x for x in logs), f"跳过必须留 log; logs={logs}"
    bnd = [s for s in steps if s["etf_code"] == "BND"]
    assert sorted(s["seq"] for s in bnd) == [1, 2, 3, 5], "卖出日 == 运行日属边界, 必须照补"
    assert [s["sell_date"] for s in bnd if s["seq"] == 5] == ["20261224"]
    new = [s for s in steps if s["etf_code"] == "NEW"]
    assert sorted(s["seq"] for s in new) == [1, 2, 3, 5]
    assert [s["sell_date"] for s in new if s["seq"] == 5] == ["20270104"]


def test_migration_backfills_normal_group_without_explicit_run_date(monkeypatch):
    """③ 迁移+正常卖出行照常补; 未显式传运行日时从 now 日期段取(L51: 仍不调 date.today)。"""
    logs = []
    monkeypatch.setattr(m, "log", lambda msg: logs.append(str(msg)))
    steps = [_seq1("20261221", "NEW", "新组", ts=80.0)]
    changed = m._backfill_missing_seqs(steps, CAL_FULL, "2026-12-24 22:30:00")

    assert changed is True
    new = [s for s in steps if s["etf_code"] == "NEW"]
    assert sorted(s["seq"] for s in new) == [1, 2, 3, 5]
    assert [s["sell_date"] for s in new if s["seq"] == 5] == ["20270104"]
    assert all(s.get("backfilled") is True for s in new if s["seq"] != 1)
