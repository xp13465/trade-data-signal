# -*- coding: utf-8 -*-
"""csi_000813(细分化工)结构性移出信号宇宙 自测(2026-11-30 用户拍板方案 A)。

任务书: /tmp/task-csi000813-exit-20261130.md;依据: /tmp/debt6-research-report-20261129.md §6。

覆盖(任务书证据用例 ②③ + §23.3 同类面):
  ① 宇宙取数: indicators.yaml csi_000813 enabled:false → signals.compute() 不加载该指数;
     indices_for_market(concept) / board_ids 派生不含它; 盘中历史信号宇宙腾讯补采映射表不含它。
  ② 宇宙声明: universe_rules.yaml 存在 structural_exit 条目(mode=absent + 理由 + disclosure_token)。
  ③ 公示↔配置一致(机检): check_universe_alignment.assertion5 对真实仓库 PASS;
     变异(把指数 enabled 加回 / board_etf_map 仍带数据 / 任一公示文件漏 token)→ 必 FAIL。
  ④ 冻结表孤儿检测: structural_exit 指数的冻结键不报孤儿(停采消失是预期), 其他指数照常报
     (真故障判别维度不丢)。

零外部依赖: 只读仓库内配置/源码文本 + 纯函数; 不连生产 DB / 不联网 / 不写仓库。
"""
import sys
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml", reason="CI 需 pyyaml")
pd = pytest.importorskip("pandas")

ROOT = Path(__file__).absolute().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

IID = "csi_000813"
TOKEN = "细分化工(csi_000813)"
FE_FILES = ("purpose-notes.js", "lab.js", "app.js")


def _load_yaml(rel):
    with open(ROOT / rel, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _indicator():
    cfg = _load_yaml("config/indicators.yaml")
    return cfg, next(i for i in cfg.get("indices", []) if i.get("id") == IID)


def _structural_exit_cat(rules):
    return next((c for c in (rules.get("excluded_categories") or [])
                 if c.get("structural_exit")), None)


# ── ① 宇宙取数不含 csi_000813 ────────────────────────────────────────────────

def test_indicator_disabled_in_config():
    """结构性移出的源头开关: enabled 必须明确为 False(停采/停产信号)。"""
    _, ind = _indicator()
    assert ind.get("enabled", True) is False, f"{IID} 仍 enabled={ind.get('enabled')!r}"


def test_indices_for_market_excludes_concept():
    """首页/行业页概念列表取数(indices_for_market)不含它(与 board_ids 同款 enabled 过滤)。"""
    from app import queries
    cfg, _ = _indicator()
    ids = {i["id"] for i in queries.indices_for_market(cfg, "concept")}
    assert IID not in ids


def test_signal_compute_skips_disabled_index(monkeypatch):
    """signals.compute() 宇宙取数: disabled 指数在加载任何行情前被跳过(模拟取数返回不含它)。"""
    from app.compute import signals

    cfg = {"indices": [{"id": IID, "market": "concept", "enabled": False}], "metrics": []}
    monkeypatch.setattr(signals, "load_config", lambda: cfg)
    monkeypatch.setattr(signals, "_load_cross_score", lambda: pd.Series(dtype="float64"))
    monkeypatch.setattr(signals, "load_score_value", lambda _sid: pd.Series(dtype="float64"))
    monkeypatch.setattr(signals, "load_metric_value", lambda _mid: pd.Series(dtype="float64"))

    def _boom(*_a, **_k):  # disabled 指数不许触发行情加载
        raise AssertionError(f"{IID} disabled 仍被 signals.compute 加载")

    monkeypatch.setattr(signals, "_load_index_ohlc_amount", _boom)
    out = signals.compute()
    assert all(row[1] != IID for row in out), f"compute 仍产出 {IID} 信号"
    assert out == [], "仅含 disabled 指数时应零信号"


def test_tencent_intraday_map_excludes_iid():
    """盘中历史信号宇宙腾讯补采映射表不能再补该指数(移出后无信号, 死条目清掉)。"""
    from app.collector.intraday_snapshot import _SIGNAL_UNIVERSE_TENCENT_MAP
    assert IID not in _SIGNAL_UNIVERSE_TENCENT_MAP
    assert len(_SIGNAL_UNIVERSE_TENCENT_MAP) == 47, "移出后映射表 47 条(test_288 同源断言)"


# ── ② 宇宙声明(§23.6 单一事实源) ─────────────────────────────────────────────

def test_universe_rules_structural_exit_declared():
    rules = _load_yaml("config/universe_rules.yaml")
    cat = _structural_exit_cat(rules)
    assert cat is not None, "universe_rules.yaml 缺 structural_exit 声明"
    assert cat.get("match") == IID
    assert cat.get("mode") == "absent", "结构性移出必须不建 board_etf_map key(absent)"
    assert cat.get("disclosure_token") == TOKEN
    note = cat.get("note") or ""
    assert "上市" in note and ("低置信" in note or "low_confidence" in note), \
        "显式声明须写明理由(映射 ETF 上市晚/低置信)"
    # F4 反向钉清单: 删声明只留 enabled:false 必须能被断言5 抓住
    assert rules.get("expected_structural_exits") == [IID], \
        "expected_structural_exits 必须钉住 csi_000813(断言5 反向判据)"


def test_lab_js_exclusion_enumeration_includes_structural_exit():
    """F2 回归锁: 凯利区三处用户可见「回测剔除类别」枚举都要含结构性移出(§22 多展示位一致)。"""
    text = (ROOT / "static-site/lab.js").read_text(encoding="utf-8")
    assert text.count("结构性移出(细分化工 csi_000813)") >= 3, \
        "lab.js 三处剔除类别枚举(+1 data-tip / +1 title / 全信号建议 note)须同步新增项"
    assert "港股行业hk_*/空数组/结构性移出(细分化工 csi_000813)" in text


def test_disclosure_has_no_stale_track_score_claim():
    """F1 回归锁: 公示不得再写死过时的「最高 track_score 2.0」(云上实测 4.3/冻结 4.6)。"""
    names = ("config/indicators.yaml", "config/universe_rules.yaml", "README.md",
             "static-site/purpose-notes.js", "static-site/lab.js")
    # 2026-11-30 审查残余②: 补无「仅」变体(旧 universe_rules 行曾写「track_score 2.0」)。
    stale = ("最高 track_score 仅 2.0", "最高跟踪分仅 2.0", "track_score 仅 2.0",
             "最高 track_score 2.0", "最高跟踪分 2.0", "track_score 2.0")
    for name in names:
        text = (ROOT / name).read_text(encoding="utf-8")
        for phrase in stale:
            assert phrase not in text, f"{name} 仍写死过时公示数字: {phrase!r}"


# ── ③ 公示↔配置一致机检(含变异必红) ─────────────────────────────────────────

def _real_frontend_texts():
    return {name: (ROOT / "static-site" / name).read_text(encoding="utf-8") for name in FE_FILES}


def _assertion5_module():
    import check_universe_alignment as cua
    return cua


def test_disclosure_consistency_pass_on_real_repo():
    """真实仓库: 配置本体 + 三处公示一致 → assertion5 PASS(任务书证据用例③)。"""
    cua = _assertion5_module()
    indicators, _ = _indicator()
    rules = _load_yaml("config/universe_rules.yaml")
    passed, detail = cua.assertion5(indicators, rules, {}, _real_frontend_texts())
    assert passed, detail


def test_disclosure_consistency_mutations_go_red():
    """变异必红: ①enabled 加回 ②board_etf_map 仍带数据 ③任一公示文件漏 token
    ④只删 structural_exit 声明、保留 enabled:false(expected 钉清单残留)⑤连声明+钉清单一并删、
    但 purpose-notes 仍公示「结构性移出信号宇宙」(公示↔声明不对称)。"""
    cua = _assertion5_module()
    _, real_ind = _indicator()
    rules = _load_yaml("config/universe_rules.yaml")
    texts = _real_frontend_texts()

    enabled_back = {"indices": [dict(real_ind, enabled=True)]}
    assert cua.assertion5(enabled_back, rules, {}, texts)[0] is False, "enabled 加回必须 FAIL"

    assert cua.assertion5({"indices": [real_ind]}, rules,
                          {IID: [{"code": "561620", "track_score": 2.0}]}, texts)[0] is False, \
        "board_etf_map 仍带数据必须 FAIL"

    for missing in FE_FILES:
        broken = dict(texts)
        broken[missing] = broken[missing].replace(TOKEN, "")
        assert cua.assertion5({"indices": [real_ind]}, rules, {}, broken)[0] is False, \
            f"{missing} 漏公示 token 必须 FAIL"

    # F4: 偏回退①只删声明, 钉清单还在 ⇒ FAIL
    no_decl = dict(rules)
    no_decl["excluded_categories"] = [c for c in rules["excluded_categories"]
                                      if not c.get("structural_exit")]
    assert cua.assertion5({"indices": [real_ind]}, no_decl, {}, texts)[0] is False, \
        "只删声明保留 enabled:false(expected 钉清单残留)必须 FAIL"

    # F4: 偏回退②声明+钉清单一并删, 但公示仍写「结构性移出信号宇宙」⇒ FAIL
    no_decl_no_expected = dict(no_decl)
    no_decl_no_expected.pop("expected_structural_exits", None)
    assert cua.assertion5({"indices": [real_ind]}, no_decl_no_expected, {}, texts)[0] is False, \
        "声明+钉清单全删但 purpose-notes 仍公示 ⇒ FAIL"


def test_reverse_probe_checks_all_three_disclosures():
    """审查残余①: 无声明时,三处公示任一残留「结构性移出」都必须 FAIL。

    旧反向探针只扫 purpose-notes.js,只清它而留 lab.js/app.js 公示时不红(M6a=True)。
    """
    cua = _assertion5_module()
    _, real_ind = _indicator()
    rules = _load_yaml("config/universe_rules.yaml")
    no_decl = dict(rules)
    no_decl["excluded_categories"] = [c for c in rules["excluded_categories"]
                                      if not c.get("structural_exit")]
    no_decl.pop("expected_structural_exits", None)
    texts = _real_frontend_texts()
    assert cua.assertion5({"indices": [real_ind]}, no_decl, {}, texts)[0] is False, \
        "三处公示全留而无声明必须 FAIL(基线反向探针)"
    for kept in FE_FILES:
        broken = {name: (texts[name] if name == kept else texts[name].replace("结构性移出", ""))
                  for name in FE_FILES}
        assert cua.assertion5({"indices": [real_ind]}, no_decl, {}, broken)[0] is False, \
            f"仅 {kept} 残留「结构性移出」而无声明必须 FAIL(三处任一残留即红)"


# ── ④ 冻结表孤儿检测豁免(判别维度不丢) ───────────────────────────────────────

def test_freeze_orphan_detection_exempts_structural_exit_only():
    try:
        import signal_kelly_backtest as sk
    except Exception as _e:  # pragma: no cover - 环境缺依赖
        pytest.skip(f"signal_kelly_backtest 不可用: {_e}")
    assert sk._iid_in_excluded_category(IID) is True, "结构性移出必须命中宇宙排除(回测读侧剪枝)"

    freeze = {
        f"20261019|{IID}|buy_aux": {"code": "561620"},
        "20260101|hs300|buy": {"code": "510300"},
    }
    orphans = sk._detect_freeze_orphan_buy_events(freeze, present_di=set())
    assert ("20261019", IID, "buy_aux") not in orphans, "结构性移出指数的冻结键不应报孤儿"
    assert ("20260101", "hs300", "buy") in orphans, "其他指数的真孤儿必须照常报(判别维度不丢)"