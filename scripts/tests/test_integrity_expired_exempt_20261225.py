# -*- coding: utf-8 -*-
"""check_data_integrity × #428 新门槛耦合小修(#431, 2026-12-25)。

背景(#428 审查 O1): check_data_integrity.check_nextday_plan 的 seq 链完整性检查
(旧 L2544-2559)要求「每个有买入计划的执行日」必须覆盖 seq 1/2/3/5, 缺任一=FAIL。
而 #428 到期门槛起, 卖出日早于运行日的「过期组」生成器不再回填 seq2/3/5(防补出过期
「待执行」卖出行), 遗留的「过期且仅 seq1」组会永久停在缺链状态 ⇒ 一旦出现即每轮 deploy
多一条告警噪声(nextday_plan 属告警级 ALERT_ONLY_CHECKS, deploy.sh rc=3 只告警不阻断、
继续部署; 实际影响=告警噪声而非断部署, 2026-12-25 审查更正)。

修法(方案① 检查器侧豁免, 真实判据): 提取纯函数 _nextday_steps_chain_error(steps, today):
  - 未到期组(卖出窗口未过)仍严格要求 1/2/3/5 —— 真实守卫不放松;
  - 过期组(卖出窗口 D+10 已过, 见 _nextday_day_expired)豁免 —— 历史持仓已过卖出窗口;
  - 日历不可用时不豁免(保守, 宁可多报不放松)。

到期判据: (day, today] 内交易日数 >= 10, 等价于生成器 seq5 D+10 卖出日
_nth_trading_day_after(trade_dates, day, 9) < today(与 #428 到期门槛同口径)。

证据用例(§5.7 先写定, 日期注入冻结运行日 L51, 非时敏):
  ① 正常完整组(1/2/3/5) → PASS;
  ② 真实不完整组(缺 seq2 但未到期) → 仍 FAIL(守卫不放宽);
  ③ 过期 + 仅 seq1 → 豁免通过;
  ②' 过期 + 仍缺链但卖出日当天(lag=9 未过期) → 仍 FAIL(边界精确, 不提前豁免);
  ④ 纯卖出行(独立卖出日无 buy) → 不要求买入链;
  ⑤ 混合日: 过期不完整组 + 未到期完整组 → PASS(豁免按日生效, 不误伤他日);
  ⑥ 混合日: 过期不完整组 + 未到期不完整组 → FAIL(未到期那日仍拦);
  ⑦ 日历不可用(lag 抛/None) → 不豁免(保守)。
"""
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
REPO_ROOT = SCRIPTS.parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import check_data_integrity as cdi  # noqa: E402

import datetime as _dt  # noqa: E402

# 冻结参考日(真实历史交易日, 日历已提交且历史不变 ⇒ 确定性, 无关真实 today):
#   买入执行日 BUY=20260907(周一); (20260907, today] 交易日数:
#     today=20260918 → 9(卖出日当天, 未过期); today=20260921 → 10(过期)
BUY = "20260907"
TODAY_SELLDAY = _dt.date(2026, 9, 18)     # lag=9, D+10 卖出日==today, 未过期
TODAY_EXPIRED = _dt.date(2026, 9, 21)     # lag=10, D+10 < today, 过期
TODAY_FAR = _dt.date(2026, 10, 22)        # lag=27, 深过期


def _grp(day, seqs, etf="560010"):
    return [{"date": day, "etf_code": etf, "seq": s, "action": "buy"} for s in seqs]


def test_evidence_1_complete_pass():
    """① 正常完整组 → PASS(None)。"""
    assert cdi._nextday_steps_chain_error(_grp(BUY, [1, 2, 3, 5]), TODAY_SELLDAY) is None


def test_evidence_2_recent_incomplete_fail():
    """② 真实不完整组(缺 seq2 但未到期) → 仍 FAIL(守卫不放宽)。"""
    err = cdi._nextday_steps_chain_error(_grp(BUY, [1, 3, 5]), TODAY_SELLDAY)
    assert err is not None
    assert "缺 seq[2]" in err
    assert BUY in err


def test_evidence_3_expired_only_seq1_exempt():
    """③ 过期 + 仅 seq1 → 豁免通过(None)。"""
    assert cdi._nextday_steps_chain_error(_grp(BUY, [1]), TODAY_EXPIRED) is None


def test_boundary_sellday_not_yet_expired_still_fail():
    """②' 过期组但处于卖出日当天(lag=9 未过期) → 仍 FAIL(边界精确, 不提前豁免)。"""
    err = cdi._nextday_steps_chain_error(_grp(BUY, [1]), TODAY_SELLDAY)
    assert err is not None
    assert "缺 seq[2, 3, 5]" in err


def test_sell_only_day_not_required():
    """④ 纯卖出行(独立卖出日无 buy) → 不要求买入链 → PASS。"""
    steps = [{"date": BUY, "etf_code": "560010", "seq": 5, "action": "sell"}]
    assert cdi._nextday_steps_chain_error(steps, TODAY_SELLDAY) is None


def test_mixed_expired_plus_recent_complete_pass():
    """⑤ 混合: 过期不完整组 + 未到期完整组 → PASS(豁免按日生效, 不误伤他日)。"""
    expired_bad = _grp(BUY, [1])                          # 过期只 seq1
    recent_ok = _grp("20260916", [1, 2, 3, 5])            # 未到期完整
    # today=20260921: BUY 过期(lag=10); 20260916 lag = ? 仍 <10 → 未到期
    assert cdi._nextday_steps_chain_error(expired_bad + recent_ok, TODAY_EXPIRED) is None


def test_mixed_expired_plus_recent_incomplete_fail():
    """⑥ 混合: 过期不完整组 + 未到期不完整组 → FAIL(未到期那日仍拦)。"""
    expired_bad = _grp(BUY, [1])
    recent_bad = _grp("20260916", [1, 3, 5])              # 未到期缺 seq2
    err = cdi._nextday_steps_chain_error(expired_bad + recent_bad, TODAY_EXPIRED)
    assert err is not None
    assert "20260916" in err
    assert BUY not in err  # 过期组已被豁免, 报错只指向未到期的那日


def test_day_expired_threshold_via_stub(monkeypatch):
    """⑦ 到期阈值精确: lag>=10 才算过期; 日历不可用/None → 不豁免(保守)。"""
    import app.calendar as appcal

    # lag=10 → 过期
    monkeypatch.setattr(appcal, "calendar_available", lambda: True)
    monkeypatch.setattr(appcal, "lag_trading_days", lambda d, today=None: 10)
    assert cdi._nextday_day_expired(BUY, TODAY_SELLDAY) is True

    # lag=9 → 未过期
    monkeypatch.setattr(appcal, "lag_trading_days", lambda d, today=None: 9)
    assert cdi._nextday_day_expired(BUY, TODAY_SELLDAY) is False

    # lag=None → 不豁免
    monkeypatch.setattr(appcal, "lag_trading_days", lambda d, today=None: None)
    assert cdi._nextday_day_expired(BUY, TODAY_SELLDAY) is False

    # 日历不可用 → 不豁免(即便 lag 假装很大也不认, 提前 return False)
    monkeypatch.setattr(appcal, "calendar_available", lambda: False)
    monkeypatch.setattr(appcal, "lag_trading_days", lambda d, today=None: 99)
    assert cdi._nextday_day_expired(BUY, TODAY_SELLDAY) is False


def test_real_calendar_lag_threshold_consistency():
    """真实日历: 卖出日当天 lag=9 未过期 / 次交易日 lag=10 过期(与生成器 D+10 同口径)。

    data/trade_dates.txt 已提交(历史日期不变) ⇒ 确定性; 日历不可用则本用例无意义,
    显式失败提示环境缺日历(CI 会 checkout 该 tracked 文件, 正常不触发)。
    """
    import app.calendar as appcal
    assert appcal.calendar_available(), "交易日历不可用(应随仓库提交 data/trade_dates.txt)"
    assert appcal.lag_trading_days(BUY, today=TODAY_SELLDAY) == 9
    assert appcal.lag_trading_days(BUY, today=TODAY_EXPIRED) == 10


def test_check_nextday_plan_wired_to_helper():
    """源码形状守卫: check_nextday_plan 必须调用 _nextday_steps_chain_error(防回退旧内联逻辑)。"""
    src = (SCRIPTS / "check_data_integrity.py").read_text(encoding="utf-8")
    assert "_nextday_steps_chain_error(steps, datetime.now().date())" in src, (
        "check_nextday_plan 未接线到 _nextday_steps_chain_error(#431 修法回归)")
