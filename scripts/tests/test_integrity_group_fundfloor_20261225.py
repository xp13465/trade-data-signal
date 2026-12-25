# -*- coding: utf-8 -*-
"""check_data_integrity 改进批(#436 + #437a, 2026-12-25)。

依据:
  #436(低危, 来自 #431 审查 C / 原 Known-issue 审查 P3): check_data_integrity 的
    auto_trade_steps seq 链完整性按「执行日 date」并集校验, 同日多 ETF 时一组缺 seq 可被
    另一组补集掩盖(真实数据当前 0 个多 ETF 日, 属隐藏漏报面)。修法 = 按 (date, etf_code)
    组校验(与生成器 date|etf 组口径一致), 补多 ETF 用例。
  #437a(数据巡逻盘点 P1-2): check_fund_score 此前只判 count>0, 「200 只/1800 只」这类
    评分塌陷或导出截断能静默过关。修法 = 数量下限 FUND_SCORE_MIN_COUNT(云上实测正常
    2000, 取 0.9×近 30 日中位 = 1800), 塌陷 → FAIL(fund_score 属告警级, 不阻断部署)。
    (fund_estimation_nav 退役不在本单, 等用户拍板。)

证据用例(§5.7 先写定, 日期注入冻结运行日 L51, 非时敏):
  #436:
    ① 同日两组互补(各组都缺, 并集凑齐 1/2/3/5) → FAIL(旧并集口径会误 PASS, 本用例锁死修法);
    ② 同日 A 组完整 + B 组缺 seq2(未到期) → FAIL, 报文点出 B 组 etf;
    ③ 同日两组都完整 → PASS;
    ④ 同日两组都缺 → FAIL 逐组报(两组 etf 都在报文里 + 总组数);
    ⑤ 过期日两组都不完整 → PASS(过期组逐组豁免);
    ⑥ 过期日不完整组 + 未到期日不完整组 → FAIL 只报未到期那组(豁免不越组泄漏);
    ⑦ 纯卖出行组(seq5 sell) 不要求买入链, 同日买入组完整 → PASS;
    ⑧ 缺 etf_code 的组仍可校验(完整 PASS / 不完整 FAIL 且报文有占位, 不崩);
    ⑨ 非 dict / 空 date 条目跳过不炸;
    ⑩ 超过 3 个不完整组 → 报文只列前 3 组 + 总组数(防告警正文爆炸);
    ⑪ 同输入两次调用报文一致(排序确定性)。
  #437a:
    ① 正常 count=2000 + 近期日期 → OK(与云上实况一致);
    ② 塌陷 count=1500 → FAIL, 报文含数量下限;
    ③ count=0 / 缺 count 字段 → FAIL(此前只 WARN, 塌陷必须可见);
    ④ 边界 count == FUND_SCORE_MIN_COUNT → OK; count = 下限-1 → FAIL;
    ⑤ 文件缺失 → FAIL;
    ⑥ 常量与生成器口径绑定: FUND_SCORE_MIN_COUNT==1800 且 export_fund_score.py 默认
       top_n 仍是 2000(任一边改而另一边没动 → 本用例红, 提示同步登记点);
    ⑦ 回归: 日期滞后 >7 天仍优先级 FAIL(数量达标不掩盖陈旧)。

跑法: python3 -m pytest -q scripts/tests/test_integrity_group_fundfloor_20261225.py
"""
from __future__ import annotations

import json
import sys
from datetime import datetime as _real_dt
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
REPO_ROOT = SCRIPTS.parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import check_data_integrity as cdi  # noqa: E402

# 冻结参考日(真实历史交易日, 日历已提交且历史不变 ⇒ 确定性, 无关真实 today):
#   买入执行日 BUY=20260907(周一): today=20260918 → lag=9(未过期); today=20260921 → lag=10(过期)
BUY = "20260907"
RECENT = "20260916"                 # 20260918 相对 lag=2 → 未到期
TODAY_SELLDAY = _real_dt(2026, 9, 18).date()
TODAY_EXPIRED = _real_dt(2026, 9, 21).date()


def _step(day, seq, etf, action="buy"):
    return {"date": day, "etf_code": etf, "seq": seq, "action": action}


def _grp(day, seqs, etf, action="buy"):
    return [_step(day, s, etf, action) for s in seqs]


# ══════════════════════ #436: (date, etf) 组校验 ══════════════════════
def test_436_1_complementary_groups_both_incomplete_fail():
    """① 同日两组互补(并集凑齐 1/2/3/5) → FAIL。旧并集口径会误 PASS, 本用例锁死修法。"""
    steps = _grp(RECENT, [1, 2], "510300") + _grp(RECENT, [3, 5], "510500")
    err = cdi._nextday_steps_chain_error(steps, TODAY_SELLDAY)
    assert err is not None, "同日两组各缺一半(并集凑齐)必须 FAIL, 不能被并集掩盖"
    assert "不完整 2 组" in err
    assert "510300" in err and "510500" in err


def test_436_2_one_complete_one_missing_fail_names_group():
    """② 同日 A 组完整 + B 组缺 seq2 → FAIL, 报文点出 B 组 etf。"""
    steps = _grp(RECENT, [1, 2, 3, 5], "510300") + _grp(RECENT, [1, 3, 5], "510500")
    err = cdi._nextday_steps_chain_error(steps, TODAY_SELLDAY)
    assert err is not None
    assert "510500" in err and "缺 seq[2]" in err
    assert "510300" not in err, "完整组不该被点名"


def test_436_3_two_complete_groups_pass():
    """③ 同日两组都完整 → PASS。"""
    steps = _grp(RECENT, [1, 2, 3, 5], "510300") + _grp(RECENT, [1, 2, 3, 5], "510500")
    assert cdi._nextday_steps_chain_error(steps, TODAY_SELLDAY) is None


def test_436_4_two_incomplete_groups_reported_each():
    """④ 同日两组都缺 → FAIL 逐组报(两组 etf 都在报文 + 总组数=2)。"""
    steps = _grp(RECENT, [1, 2], "510300") + _grp(RECENT, [1, 5], "510500")
    err = cdi._nextday_steps_chain_error(steps, TODAY_SELLDAY)
    assert err is not None
    assert "不完整 2 组" in err
    assert "510300" in err and "510500" in err
    assert "缺 seq[3, 5]" in err and "缺 seq[2, 3]" in err


def test_436_5_expired_groups_exempt_per_group():
    """⑤ 过期日两组都不完整 → PASS(过期组逐组豁免)。"""
    steps = _grp(BUY, [1], "510300") + _grp(BUY, [1], "510500")
    assert cdi._nextday_steps_chain_error(steps, TODAY_EXPIRED) is None


def test_436_6_expired_part_not_leaking_to_recent():
    """⑥ 过期不完整组 + 未到期不完整组 → FAIL 只报未到期那组(豁免不越组泄漏)。"""
    expired_bad = _grp(BUY, [1], "510300")
    recent_bad = _grp(RECENT, [1, 3, 5], "510500")
    err = cdi._nextday_steps_chain_error(expired_bad + recent_bad, TODAY_EXPIRED)
    assert err is not None
    assert RECENT in err and "510500" in err
    assert BUY not in err, "过期组应逐组豁免, 不该出现在报文里"


def test_436_7_sell_only_group_not_required():
    """⑦ 纯卖出行组(seq5 sell, 独立卖出日)不要求买入链, 同日买入组完整 → PASS。"""
    steps = _grp(RECENT, [1, 2, 3, 5], "510300") + _grp(RECENT, [5], "510500", action="sell")
    assert cdi._nextday_steps_chain_error(steps, TODAY_SELLDAY) is None


def test_436_8_missing_etf_code_tolerated():
    """⑧ 缺 etf_code 的组仍校验: 完整 PASS / 不完整 FAIL 且报文有占位, 不崩。"""
    ok = [{"date": RECENT, "seq": s, "action": "buy"} for s in (1, 2, 3, 5)]
    assert cdi._nextday_steps_chain_error(ok, TODAY_SELLDAY) is None
    bad = [{"date": RECENT, "seq": s, "action": "buy"} for s in (1, 2)]
    err = cdi._nextday_steps_chain_error(bad, TODAY_SELLDAY)
    assert err is not None and "(无etf_code)" in err


def test_436_9_non_dict_and_empty_date_skipped():
    """⑨ 非 dict / 空 date 条目跳过不炸。"""
    steps = ["junk", None, {"date": "", "etf_code": "x", "seq": 1, "action": "buy"}]
    assert cdi._nextday_steps_chain_error(steps, TODAY_SELLDAY) is None


def test_436_10_many_groups_capped_head():
    """⑩ 超过 3 个不完整组 → 报文只列前 3 组 + 总组数(防告警正文爆炸)。"""
    steps = []
    for code in ("510300", "510500", "510050", "159915"):
        steps += _grp(RECENT, [1], code)
    err = cdi._nextday_steps_chain_error(steps, TODAY_SELLDAY)
    assert err is not None
    assert "共 4 组" in err
    assert "510500" not in err, "字典序第 4 组(510500)应被截断(只列前 3)"


def test_436_11_deterministic_message():
    """⑪ 同输入两次调用报文一致(分组排序确定性)。"""
    steps = _grp(RECENT, [1], "510500") + _grp(RECENT, [1], "510300")
    a = cdi._nextday_steps_chain_error(steps, TODAY_SELLDAY)
    b = cdi._nextday_steps_chain_error(list(reversed(steps)), TODAY_SELLDAY)
    assert a is not None and a == b


def test_436_standard_seqs_aligned_with_generator():
    """登记点对账: 生成器 STANDARD_SEQS 必须仍是 (1,2,3,5)(与检查器硬编码一致)。

    check_data_integrity 用字面量 (1, 2, 3, 5), 生成器 nextday_plan_generator.py 用
    STANDARD_SEQS 常量。任一边改了链定义而另一边没跟 → 本用例红(§22 代码内常量登记点)。
    """
    import ast

    src = (SCRIPTS / "nextday_plan_generator.py").read_text(encoding="utf-8")
    vals = [
        n.value for n in ast.walk(ast.parse(src))
        if isinstance(n, ast.Assign)
        and any(getattr(t, "id", "") == "STANDARD_SEQS" for t in n.targets)
    ]
    assert vals, "nextday_plan_generator.py 的 STANDARD_SEQS 定义不见了(登记点漂移)"
    assert ast.literal_eval(vals[0]) == (1, 2, 3, 5), (
        "生成器标准 seq 链变了 → check_data_integrity 的 (1, 2, 3, 5) 必须同步")


def test_436_source_shape_guard_group_key():
    """源码形状守卫: 链校验必须按 (date, etf_code) 分组(防回退日并集)。"""
    src = (SCRIPTS / "check_data_integrity.py").read_text(encoding="utf-8")
    assert 'groups.setdefault((day, etf)' in src, "seq 链校验回退成日并集(#436 修法回归)"
    assert "by_day" not in src, "旧的按日并集变量 by_day 不应残留"


# ══════════════════════ #437a: fund_score 数量下限 ══════════════════════
def _freeze(monkeypatch, ymd: str):
    """冻结 cdi.datetime.now() 到指定 today(YYYYMMDD), 其余行为透传真 datetime。"""
    y, m, d = int(ymd[:4]), int(ymd[4:6]), int(ymd[6:])

    class _FrozenDT:
        _now = _real_dt(y, m, d, 12, 0, 0)

        @staticmethod
        def strptime(s, fmt):
            return _real_dt.strptime(s, fmt)

        @classmethod
        def now(cls, tz=None):
            return cls._now

    monkeypatch.setattr(cdi, "datetime", _FrozenDT)


def _write_fund_score(dd: Path, payload: dict) -> None:
    dd.mkdir(parents=True, exist_ok=True)
    (dd / "fund_score.json").write_text(json.dumps(payload), encoding="utf-8")


def test_437_1_normal_2000_ok(monkeypatch, tmp_path):
    """① 正常 count=2000 + 近期日期 → OK(与云上实况一致)。"""
    _freeze(monkeypatch, "20261225")
    _write_fund_score(tmp_path, {"date": "20261224", "count": 2000})
    r = cdi.check_fund_score(tmp_path)
    assert r.status == "ok", r.msg


def test_437_2_collapse_below_floor_fail(monkeypatch, tmp_path):
    """② 塌陷 count=1500 → FAIL, 报文含数量下限。"""
    _freeze(monkeypatch, "20261225")
    _write_fund_score(tmp_path, {"date": "20261224", "count": 1500})
    r = cdi.check_fund_score(tmp_path)
    assert r.status == "fail", r.msg
    assert str(cdi.FUND_SCORE_MIN_COUNT) in r.msg
    assert "1500" in r.msg


def test_437_3_zero_or_missing_count_fail(monkeypatch, tmp_path):
    """③ count=0 / 缺 count 字段 → FAIL(此前只 WARN, 塌陷必须可见)。"""
    _freeze(monkeypatch, "20261225")
    _write_fund_score(tmp_path, {"date": "20261224", "count": 0})
    assert cdi.check_fund_score(tmp_path).status == "fail"
    _write_fund_score(tmp_path, {"date": "20261224"})
    r = cdi.check_fund_score(tmp_path)
    assert r.status == "fail" and "count" in r.msg


def test_437_4_boundary_floor(monkeypatch, tmp_path):
    """④ 边界 count == 下限 → OK; 下限-1 → FAIL。"""
    _freeze(monkeypatch, "20261225")
    _write_fund_score(tmp_path, {"date": "20261224", "count": cdi.FUND_SCORE_MIN_COUNT})
    assert cdi.check_fund_score(tmp_path).status == "ok"
    _write_fund_score(tmp_path, {"date": "20261224", "count": cdi.FUND_SCORE_MIN_COUNT - 1})
    assert cdi.check_fund_score(tmp_path).status == "fail"


def test_437_5_missing_file_fail(tmp_path):
    """⑤ 文件缺失 → FAIL。"""
    r = cdi.check_fund_score(tmp_path)
    assert r.status == "fail"


def test_437_6_floor_tied_to_generator_top_n():
    """⑥ 常量与生成器口径绑定: 1800 + export_fund_score.py 默认 top_n 仍 2000。

    任一边改而另一边没动 → 红(提示同步登记点, 防「生成器缩到 1000 只、检查器还按 1800
    报警」或「塌陷阈值被顺手改掉」两头静默漂移)。
    """
    assert cdi.FUND_SCORE_MIN_COUNT == 1800, (
        "数量下限调整须同时复核云上实测中位 + export_fund_score.py top_n(见常量注释)")
    src = (SCRIPTS / "export_fund_score.py").read_text(encoding="utf-8")
    assert "top_n = 2000" in src, (
        "export_fund_score.py 默认 top_n 不再是 2000 → 必须同步 FUND_SCORE_MIN_COUNT 登记点")
    cdi_src = (SCRIPTS / "check_data_integrity.py").read_text(encoding="utf-8")
    assert "count < FUND_SCORE_MIN_COUNT" in cdi_src, "check_fund_score 未接线到数量下限(#437a 回归)"


def test_437_7_stale_still_fail_first(monkeypatch, tmp_path):
    """⑦ 回归: 日期滞后 >7 天仍优先 FAIL(数量达标不掩盖陈旧)。"""
    _freeze(monkeypatch, "20261225")
    _write_fund_score(tmp_path, {"date": "20261210", "count": 2000})
    r = cdi.check_fund_score(tmp_path)
    assert r.status == "fail" and "滞后" in r.msg
