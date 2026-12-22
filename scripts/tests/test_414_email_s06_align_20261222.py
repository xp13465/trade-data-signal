#!/usr/bin/env python3
"""test_414_email_s06_align_20261222.py - #414 邮件链 AI 主推键集 S06 对齐单测

规范: CLAUDE.md §22(跨端一致) + §5.4⑥(v1.1.23 发版联动) + §23.2(修bug三铁律-自测全覆盖)
+ §23.3(举一反三: 同一判定被邮件主推/邮件徽标/飞书 post 三消费点共用, 本文件全链覆盖)。

【背景】scripts/check_signals.py 邮件链(含飞书同链)的 AI 主推候选过滤 + 降亏徽标
从静态 AI_MACRO_KEYS=NEW14 白名单切换为 S06 按日基座判定(_s06_fade_hit):
  - 基座唯一事实源 = static-site/data/kelly_mode_s06_state.json(前端 common.js 同源文件)
  - 判定主源 = overview 注入层 mode_votes[base](queries._ai_macro_mode_votes, 含
    bullAuxBackupStop 特判, 零键表复刻)
  - 兜底语义 = #413 三级退化(>coverage_end → current.mode→daily末行→off_base 延续);
    <coverage_start → off_base 旧行为; 覆盖期缺行/快照缺失 → fail-open+警示

【覆盖】见 docstring 各分节; 全部用例 fixture 化快照(tmp_path), 不读主仓真快照、
不依赖 date.today()(无隔天红风险), 不发任何真实外发(纯函数层)。

跑法: python3 -m pytest -q scripts/tests/test_414_email_s06_align_20261222.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).absolute().parent.parent))
import check_signals as cs  # noqa: E402

# 断言计数下限(防收集/执行异常致「0 断言假绿」, §18 L49)
_MIN_ASSERTIONS = 40
_N = [0]


def _chk(cond, msg=""):
    _N[0] += 1
    assert cond, msg


# ── 快照 fixture ──────────────────────────────────────────────────────────
SNAP = {
    "on_base": "a9",
    "off_base": "new14",
    "coverage_start": "2026-11-01",
    "coverage_end": "2026-12-21",
    "current": {"mode": "a9", "date": "2026-12-21"},
    "daily": [
        {"date": "2026-12-20", "effective_mode": "new14"},
        {"date": "2026-12-21", "effective_mode": "a9"},
    ],
}


@pytest.fixture(autouse=True)
def _fresh_s06_caches():
    """每个用例重置模块级快照/基座缓存(缓存跨用例污染=假结论)。"""
    cs._S06_STATE_CACHE.clear()
    cs._S06_STATE_CACHE.update({"data": None, "tried": False, "by_date": None})
    cs._S06_BASE_CACHE.clear()
    yield


@pytest.fixture
def snap_file(tmp_path, monkeypatch):
    """快照落到 tmp_path 并把 S06_STATE_PATH 指过去(不读主仓真快照)。"""
    def _write(data: dict | None):
        p = tmp_path / "kelly_mode_s06_state.json"
        if data is None:
            p.unlink(missing_ok=True)
        else:
            p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        monkeypatch.setattr(cs, "S06_STATE_PATH", p)
        cs._S06_STATE_CACHE.clear()
        cs._S06_STATE_CACHE.update({"data": None, "tried": False, "by_date": None})
        cs._S06_BASE_CACHE.clear()
        return p
    _write(SNAP)
    return _write


# ── ① _s06_base_for_date: 分支矩阵(#413 兜底语义) ──────────────────────────
def test_base_for_date_branches(snap_file):
    # 命中按日行
    _chk(cs._s06_base_for_date("2026-12-21") == ("a9", ""), "命中行应返回当日基座")
    _chk(cs._s06_base_for_date("20261220") == ("new14", ""), "日期应容忍非数字字符(20261220)")
    # 未知基座 → off_base 兜底
    _write = dict(SNAP, daily=[{"date": "2026-12-21", "effective_mode": "weird9"}])
    snap_file(_write)
    _chk(cs._s06_base_for_date("2026-12-21") == ("new14", "bad_mode_fallback"), "未知基座应退化 off_base")
    # 晚于 coverage_end → current.mode 延续(#413 三级退化第 1 级)
    snap_file(SNAP)
    _chk(cs._s06_base_for_date("2026-12-22") == ("a9", "out_of_range_fallback"),
         ">coverage_end 应取 current.mode 延续而非静态 off_base")
    # current.mode 非法 → daily 末行 effective_mode 延续(第 2 级)
    _write2 = dict(SNAP, current={"mode": "off", "date": "2026-12-21"})
    snap_file(_write2)
    _chk(cs._s06_base_for_date("2026-12-22") == ("a9", "out_of_range_fallback"),
         "current.mode 非法应退化到 daily 末行 effective_mode=a9")
    # current 与 daily 末行均非法 → off_base(第 3 级)
    _write3 = dict(SNAP, current={"mode": "off", "date": "2026-12-21"},
                   daily=[{"date": "2026-12-20", "effective_mode": "weird9"},
                          {"date": "2026-12-21", "effective_mode": "weird9"}])
    snap_file(_write3)
    _chk(cs._s06_base_for_date("2026-12-22") == ("new14", "out_of_range_fallback"),
         "前两级均非法应退化 off_base=new14")
    # 早于 coverage_start → off_base 旧行为
    snap_file(SNAP)
    _chk(cs._s06_base_for_date("2026-10-15") == ("new14", "out_of_range_fallback"),
         "<coverage_start 应 off_base 旧行为")
    # 覆盖期内缺行 → (None, no_row) fail-open
    _chk(cs._s06_base_for_date("2026-12-19") == (None, "no_row"), "覆盖期缺行应 fail-open")
    # 空日期
    _chk(cs._s06_base_for_date("") == (None, "no_date"), "空日期 no_date")
    # per-date 缓存生效(二次调用同结果)
    _chk(cs._s06_base_for_date("2026-12-21") == ("a9", ""), "二次调用应走缓存同结果")


def test_state_missing_fail_open(snap_file):
    # 快照文件不存在 → 真降级
    snap_file(None)
    _chk(cs._s06_state() is None, "快照缺失应返回 None(真降级)")
    _chk(cs._s06_base_for_date("2026-12-21") == (None, "not_loaded"), "快照缺失基座=None")
    _hit, _keys, _base = cs._s06_fade_hit({"ai_macro": {"mode_votes": {"a9": False}}}, "2026-12-21")
    _chk((_hit, _keys, _base) == (False, [], None), "快照缺失应 fail-open 不过滤(前端同款)")
    # 字段缺失(daily 空) → 真降级
    snap_file({"on_base": "a9", "off_base": "new14", "daily": []})
    _chk(cs._s06_state() is None, "daily 空应返回 None(字段校验同前端 _tdsS06StateEnsure)")


# ── ② _s06_fade_hit: 判定矩阵 ─────────────────────────────────────────────
def _mk(votes: dict | None, filters: list) -> dict:
    am = {"filters": filters}
    if votes is not None:
        am["mode_votes"] = votes
    return {"ai_macro": am}


def test_fade_hit_a9_vs_new14(snap_file):
    """核心场景: excludeSpecialBear ∈ a9 ∉ NEW14(12-21 病灶键), 基座决定拦不拦。"""
    m = _mk({"a9": False, "new14": True}, ["excludeSpecialBear"])
    _hit, _keys, _base = cs._s06_fade_hit(m, "2026-12-21")     # a9 基座日
    _chk(_base == "a9", "a9 日基座应为 a9")
    _chk(_hit is True, "a9 基座日 excludeSpecialBear 应拦(12-21 病灶修复点)")
    _chk(_keys == ["excludeSpecialBear"], "缘由键应为熊市交叉")
    _hit2, _keys2, _base2 = cs._s06_fade_hit(m, "2026-12-20")   # new14 基座日
    _chk(_base2 == "new14", "new14 日基座应为 new14")
    _chk(_hit2 is False, "new14 基座日 excludeSpecialBear 不在键集不拦(防误伤, 行为与旧白名单一致)")
    # NEW14 键在两基座都拦(键集交集路径的对称面)
    m14 = _mk({"a9": False, "new14": False}, ["greedy15"])
    _chk(cs._s06_fade_hit(m14, "2026-12-21")[0] is True, "greedy15 a9 日应拦")
    _chk(cs._s06_fade_hit(m14, "2026-12-20")[0] is True, "greedy15 new14 日应拦")
    # 不拦时缘由键恒空(不展示半截徽标)
    m_ok = _mk({"a9": True, "new14": True}, ["excludeSpecialBear"])
    _chk(cs._s06_fade_hit(m_ok, "2026-12-21") == (False, [], "a9"), "不拦时键恒空")


def test_fade_hit_bull_special_derivation(snap_file):
    """交集空但 mode_votes[base]=False ⇒ 纯 bullAuxBackupStop 特判(确定性推导)。"""
    m = _mk({"a9": False, "new14": True}, [])                   # filters 空=交集必空
    _hit, _keys, _base = cs._s06_fade_hit(m, "2026-12-21")
    _chk(_hit is True, "mode_votes a9=False 应拦(bull 特判)")
    _chk(_keys == ["bullAuxBackupStop"], "交集空但拦应推导为 bullAuxBackupStop")
    _chk("bullAuxBackupStop" in cs.AI_MACRO_KEY_CN, "bullAuxBackupStop 须有中文名(#414 补)")
    _chk(cs.AI_MACRO_KEY_CN["bullAuxBackupStop"] == "牛市×辅备买全停", "中文名须与前端权威一致")
    # mode_votes 缺失(存量旧 overview) → 回退键集交集(不含 bull 特判, 保守放行)
    m_legacy = _mk(None, [])
    _chk(cs._s06_fade_hit(m_legacy, "2026-12-21") == (False, [], "a9"),
         "mode_votes 缺失+filters 空应不拦(bull 特判不可判, 保守放行)")
    m_legacy2 = _mk(None, ["excludeSpecialBear"])
    _chk(cs._s06_fade_hit(m_legacy2, "2026-12-21")[0] is True, "回退路径 a9 键集交集命中应拦")


def test_fade_hit_cn_coverage_union(snap_file):
    """§22/机检 A3: 中文名须覆盖 a9∪new14 全部 23 键(缺=邮件徽标英文裸键直出)。"""
    a9 = cs._S06_BASE_PRESET_KEYS["a9"]
    n14 = cs._S06_BASE_PRESET_KEYS["new14"]
    _chk(len(a9) == 17 and len(n14) == 14, f"键集规模 a9=17/new14=14, 实得 {len(a9)}/{len(n14)}")
    for k in a9 | n14:
        _chk(k in cs.AI_MACRO_KEY_CN or k in cs.AI_MACRO_BACKUP_KEY_CN, f"键 {k} 缺中文名")


# ── ③ build_ai_suggest_map: 12-21 场景端到端 ────────────────────────────────
def _sig(iid, sig):
    return {"index_id": iid, "signal": sig}


def _stats_for(iid, sig, score):
    return {iid: {sig: {"10d": {"score": score}}}}


def test_ai_suggest_map_12_21_scenario(snap_file):
    """12-21 病灶复现: a9 基座日基建/交通(熊市交叉)不进 top1; new14 基座日行为不变。"""
    sigs = [_sig("s_jj", "buy_aux"), _sig("s_jt", "buy_aux"), _sig("s_kh", "buy")]
    # 基建/交通命中熊市交叉(基建分更高); 空港未命中
    om = {
        ("s_jj", "buy_aux"): {"_bt_in_universe": True,
                               "ai_macro": {"filters": ["excludeSpecialBear"],
                                            "mode_votes": {"a9": False, "new14": True}},
                               "etfs": [{"track_score": 90}]},
        ("s_jt", "buy_aux"): {"_bt_in_universe": True,
                               "ai_macro": {"filters": ["excludeSpecialBear"],
                                            "mode_votes": {"a9": False, "new14": True}},
                               "etfs": [{"track_score": 80}]},
        ("s_kh", "buy"): {"_bt_in_universe": True,
                          "ai_macro": {"filters": [], "mode_votes": {"a9": True, "new14": True}},
                          "etfs": [{"track_score": 70}]},
    }
    stats = {}
    stats.update(_stats_for("s_jj", "buy_aux", 0.9))
    stats.update(_stats_for("s_jt", "buy_aux", 0.8))
    stats.update(_stats_for("s_kh", "buy", 0.7))
    # a9 日(2026-12-21): 基建/交通被降亏过滤, top1=空港
    top = cs.build_ai_suggest_map(sigs, om, stats, "2026-12-21")
    _chk(top == {("s_kh", "buy"): 1}, f"a9 日 top1 应为空港(基建/交通被拦), 实得 {top}")
    # new14 日(2026-12-20): 基建/交通不拦, top1=基建(分数最高)
    top2 = cs.build_ai_suggest_map(sigs, om, stats, "2026-12-20")
    _chk(top2 == {("s_jj", "buy_aux"): 1}, f"new14 日 top1 应为基建, 实得 {top2}")
    # _calc_signal_markers 徽标: a9 日基建=AI降亏+缘由, 当日已满不再出现(被降亏优先)
    ai_sg = cs.build_ai_suggest_map(sigs, om, stats, "2026-12-21")
    mk_jj = cs._calc_signal_markers(sigs[0], om, stats, ai_sg, "2026-12-21")
    _chk(mk_jj["ai_fade"] is True, "a9 日基建徽标应 AI降亏")
    _chk(mk_jj["ai_fade_keys"] == ["excludeSpecialBear"], "徽标缘由键=熊市交叉")
    _chk(mk_jj["ai_full"] is False, "降亏命中不应再标当日已满")
    label = cs._ai_fade_label(mk_jj)
    _chk(label == "AI降亏·建议回避【追关注×熊市交叉(四档)】",
         f"徽标文案应为 12-21 病灶目标文案, 实得 {label}")
    # 邮件/飞书徽标文本一致(§23.10)
    html = cs._signal_marker_badge_html(mk_jj)
    text = cs._signal_marker_badge_text(mk_jj)
    _chk("AI降亏·建议回避【追关注×熊市交叉(四档)】" in html, "邮件 HTML 徽标含缘由")
    _chk("AI降亏·建议回避【追关注×熊市交叉(四档)】" in text, "飞书文本徽标含同款缘由(§23.10)")
    # new14 日同一信号: 不拦且为 top1 → AI建议1
    ai_sg2 = cs.build_ai_suggest_map(sigs, om, stats, "2026-12-20")
    mk_jj2 = cs._calc_signal_markers(sigs[0], om, stats, ai_sg2, "2026-12-20")
    _chk(mk_jj2["ai_fade"] is False and mk_jj2["ai_rank"] == 1,
         "new14 日基建应为 AI建议1(改前行为不变=防误伤)")


def test_ai_suggest_map_date_empty_fail_open(snap_file):
    """调用方未传 date(防御): fail-open 不过滤, 与快照真降级同口径。"""
    sigs = [_sig("s_a", "buy_aux")]
    om = {("s_a", "buy_aux"): {"_bt_in_universe": True,
                               "ai_macro": {"filters": ["excludeSpecialBear"],
                                            "mode_votes": {"a9": False}},
                               "etfs": [{"track_score": 50}]}}
    top = cs.build_ai_suggest_map(sigs, om, {}, "")
    _chk(top == {("s_a", "buy_aux"): 1}, "date 为空应 fail-open 不过滤")


def test_new14_base_day_old_behavior_parity(snap_file):
    """new14 基座日: 旧静态白名单能拦的仍拦/不能拦的仍不拦(逐位一致, 防误伤)。"""
    # 每个 NEW14 键 + mode_votes new14=False → 拦
    for k in sorted(cs.AI_MACRO_KEYS):
        m = _mk({"new14": False}, [k])
        _chk(cs._s06_fade_hit(m, "2026-12-20")[0] is True, f"new14 日 {k} 应拦(旧白名单行为)")
    # a9 独有键 + new14 票 True → 不拦(旧白名单不拦)
    m = _mk({"new14": True}, ["excludeSpecialBear"])
    _chk(cs._s06_fade_hit(m, "2026-12-20")[0] is False, "new14 日 a9 独有键不应拦(旧行为)")


# ── ④ 源码形状(锚点在位, 防回退) ───────────────────────────────────────────
def test_source_shape_s06_contract():
    """机检 A2 源契约的镜像守卫: 判定路径在源码中在位(人为回退到静态白名单即红)。"""
    src = (Path(__file__).parent.parent / "check_signals.py").read_text(encoding="utf-8")
    _chk("_s06_fade_hit(" in src, "_s06_fade_hit 判定函数须在位")
    _chk("S06_STATE_PATH" in src and "kelly_mode_s06_state.json" in src, "同源快照路径须在位")
    _chk("_votes.get(base) is False" in src, "mode_votes 表决形态须在位")
    # 主推过滤/徽标/主流程统计三消费点都走 _s06_fade_hit(§23.3 举一反三)
    n_calls = src.count("_s06_fade_hit(")
    _chk(n_calls >= 4, f"消费点≥4(主推过滤/徽标/main统计/单测自身), 实得 {n_calls}")


def test_min_assertions():
    """断言计数下限(防 0 断言假绿)。"""
    assert _N[0] >= _MIN_ASSERTIONS, f"断言数 {_N[0]} < 下限 {_MIN_ASSERTIONS}"
