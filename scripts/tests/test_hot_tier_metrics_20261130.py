# -*- coding: utf-8 -*-
"""HOT 档指标单一数据源守卫(2026-11-30 用户拍板方案 A:统一 v1.1.7 现网基准口径)。

【目的】锁死两条:
  ① 展示文案不再各自硬编码回测数字 —— static-site/common.js(模式下拉 hotTip)与
     static-site/lab.js(组成对比卡)里旧口径数字出现次数必须为 0, 数字只许活在
     static-site/hot-tier-metrics.json 这一份单一数据源里;
  ② 单一数据源不许被静默掏空 —— JSON 的必填键必须在场, 且「拍板值」被冻结断言
     (改为新口径须用户拍板 + 同步改本测试)。

【背景】2026-11-23 实施时同一档 a9 两处文案用了两套数字(下拉=现网 v1.1.7/K1/费后 11-19 口径,
  对比卡=2026-08 挖掘 on9 口径), 用户在同一页面看到两个值。2026-11-29 旧债调研定级 P2,
  2026-11-30 用户拍板统一到现网基准口径(101,467 / 近1年 +7,494 / 回撤 -13,633)并做单一数据源。
  2026-11-30 组 2 已从会话转录恢复原 11-22 报告+计算脚本, 重放对账=一致(2011-2025 逐位 0 差异,
  残差仅 2026 未平仓估值时点 +1,382.50 元); 产物链落在 docs/kelly/analysis/hot-tier-metrics-repro-20261130/,
  JSON 的 source.artifact / source.repro / source.residual 指向它(本测试 ⑤ 锁定)。

【方法口径】读真实文件(不读 min 产物; min 每次发布由 build_min 从源重建):
  · 禁数面 = static-site/common.js + static-site/lab.js 源文件全文(含注释, 防止注释里留旧值误导后人);
  · 数据面 = static-site/hot-tier-metrics.json;
  · 接线面 = 两处 JS 必须引用该 JSON / 走统一取数函数, 防「JSON 留着但页面又改回硬编码」。

【输入依赖】仓库内静态文件。HOT_TIER_TEST_ROOT 环境变量可把根目录指到临时副本(仅用于变异测试)。
【输出】pytest PASS/FAIL。CI 挂载: .github/workflows/ci.yml ⑧(scripts/tests/ 限定收集)。
【复现命令】cd /Users/linhuichen/code/trade && .venv/bin/python -m pytest -q scripts/tests/test_hot_tier_metrics_20261130.py
"""
import json
import os
import re
from pathlib import Path

ROOT = Path(os.environ.get("HOT_TIER_TEST_ROOT") or Path(__file__).absolute().parents[2]).resolve()
SITE = ROOT / "static-site"

# 用户 2026-11-30 拍板的现网基准口径值(冻结断言; 换口径 = 用户拍板 + 同步改本表)
FROZEN = {
    "a9": {"net_profit": 101467, "y1": 7494},
    "b9": {"max_dd": -13633},
}
# 弃用的 2026-08 on9 口径数字 + 现口径数字本身都不许出现在 JS 里(现口径只在 JSON)
BANNED_IN_JS = ["101,467", "119,110", "7,494", "26,630", "13,633", "12,408"]

TIER_REQUIRED_KEYS = (
    "tier", "period", "cost", "K", "overlay",
    "net_profit", "y1", "max_dd",
    "baseline_version", "data_as_of", "source",
)


def _read_site(name):
    p = SITE / name
    assert p.exists(), f"缺文件: {p}"
    return p.read_text(encoding="utf-8")


def _metrics():
    p = SITE / "hot-tier-metrics.json"
    assert p.exists(), f"缺单一数据源文件: {p}"
    return json.loads(p.read_text(encoding="utf-8"))


# ── ① 禁数面: 两处 JS 不许再出现任何口径数字 ────────────────────────────────
def test_no_hardcoded_hot_numbers_in_frontend_js():
    for name in ("common.js", "lab.js"):
        text = _read_site(name)
        hits = {n: text.count(n) for n in BANNED_IN_JS if n in text}
        assert not hits, f"static-site/{name} 仍硬编码 HOT 口径数字(hits={hits}); 数字只许放 hot-tier-metrics.json"


# ── ② 数据面: 必填键在场 + null 必须显式登记 unavailable + 拍板值冻结 ────────
def test_metrics_json_schema_and_tiers_complete():
    d = _metrics()
    for k in ("schema_version", "baseline_version", "data_as_of", "caliber", "source", "tiers"):
        assert k in d, f"hot-tier-metrics.json 缺顶层键 {k}"
    for tier in ("a9", "b9"):
        t = d["tiers"].get(tier)
        assert isinstance(t, dict), f"hot-tier-metrics.json 缺 tiers.{tier}"
        for k in TIER_REQUIRED_KEYS:
            assert k in t, f"tiers.{tier} 缺必填键 {k}(防 JSON 删字段静默)"
        assert t["tier"] == tier
        assert t["baseline_version"] == d["baseline_version"]
        assert t["data_as_of"] == d["data_as_of"]
        for k in ("net_profit", "y1", "max_dd"):
            v = t[k]
            assert v is None or (isinstance(v, (int, float)) and not isinstance(v, bool)), \
                f"tiers.{tier}.{k} 必须是数字或 null, 实得 {v!r}"
            if v is None:
                # 缺值必须显式登记原因, 防「删字段/塞 null」被静默当成没这回事
                assert k in (t.get("unavailable") or {}), \
                    f"tiers.{tier}.{k}=null 未在 unavailable 里说明原因"


def test_metrics_frozen_values_match_user_decision():
    d = _metrics()
    assert d["baseline_version"] == "v1.1.7", "基线版本变了须用户拍板并同步本测试"
    assert d["data_as_of"] == "20261119", "数据截止日变了须用户拍板并同步本测试"
    for tier, fields in FROZEN.items():
        t = d["tiers"][tier]
        for k, expect in fields.items():
            assert t.get(k) == expect, \
                f"tiers.{tier}.{k} 期望 {expect}(2026-11-30 拍板值), 实得 {t.get(k)!r}; 换口径须用户拍板"


def test_hot_tip_required_values_not_null():
    """两处 HOT 文案实际要展示的维度不许是 null(否则页面只剩降级文案)。"""
    d = _metrics()
    a9, b9 = d["tiers"]["a9"], d["tiers"]["b9"]
    assert a9.get("net_profit") is not None and a9.get("y1") is not None, "a9 下拉/对比卡文案要求 net_profit+y1"
    assert b9.get("max_dd") is not None, "b9 文案要求 max_dd"


# ── ③ 接线面: 两处 JS 真的从这份 JSON 取数, 不是 JSON 摆着好看 ──────────────
def test_frontend_wiring_reads_single_source():
    common = _read_site("common.js")
    lab = _read_site("lab.js")
    assert "hot-tier-metrics.json" in common, "common.js 未引用单一数据源 JSON"
    assert "_HOT_TIER_TIP_BUILDERS" in common and "_tdsHotTierTip" in common, \
        "common.js 的 HOT 文案未走统一构造器"
    assert "hot-tier-metrics.json" in lab, "lab.js 未引用单一数据源 JSON"
    assert "metricsTier" in lab and "_kellyHotPerfHTML" in lab, \
        "lab.js 对比卡未走统一取数实现"
    # 旧写法(card 上直接写 hotTip 字符串)不许回归
    assert not re.search(r'hot:\s*true,\s*hotTip:', lab), "lab.js 对比卡又在卡对象里直接写死 hotTip"


# ── ④ JSON 文件本身必须是能上线的小文件(架构: <100KB 走 CF Static Assets, 不进 R2) ──
def test_metrics_file_is_small_and_shippable():
    size = (SITE / "hot-tier-metrics.json").stat().st_size
    assert size < 100 * 1024, f"hot-tier-metrics.json 体积 {size}B 超过 100KB(走 CF Static Assets 的阈值)"


# ── ⑤ source 必须是「产物链」: 指向仓库内权威产物 + 复现命令 + 残差说明 ─────────
ARTIFACT_REL = "docs/kelly/analysis/hot-tier-metrics-repro-20261130/hot_metrics_authoritative_artifact.json"


def test_source_points_to_artifact_chain():
    """source 从「决策链」升级为「产物链」(2026-11-30 组 2):不指向权威产物 = 退回『产物已失』。"""
    d = _metrics()
    s = d.get("source") or {}
    art = s.get("artifact")
    assert isinstance(art, str) and art.endswith(ARTIFACT_REL), \
        f"source.artifact 须指向 {ARTIFACT_REL}, 实得 {art!r}"
    art_path = ROOT / art
    assert art_path.exists(), f"source.artifact 指向的产物文件不存在: {art_path}"
    payload = json.loads(art_path.read_text(encoding="utf-8"))
    assert payload.get("reconciliation", {}).get("published"), \
        "权威产物缺 reconciliation.published(发布值/重放值对账)"
    repro = s.get("repro") or ""
    for needle in ("build_recon_1119.py", "hot_tier_compute_recon1119.py", "hot_metrics_matrix.py"):
        assert needle in repro, f"source.repro 缺复现命令 {needle}"
    residual = s.get("residual") or ""
    assert "1,382.50" in residual and "1.36%" in residual, \
        "source.residual 须写明未平仓估值时点残差 +1,382.50 / a9 1.36%"
    # 产物链只放证据指针, 展示数值仍只活在 tiers(防 source 里另立一套数字)
    for k in ("net_profit", "y1", "max_dd"):
        assert k not in s, f"source 不许另立展示数值键 {k}; 数值只在 tiers"