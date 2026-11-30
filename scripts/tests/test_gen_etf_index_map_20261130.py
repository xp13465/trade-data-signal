# -*- coding: utf-8 -*-
"""test_gen_etf_index_map_20261130.py — ETF→指数映射生成单测(体检 P2-4 测试盲区).

monkeypatch 数据源 fund_etf_spot_df 为小 DataFrame + OUT 指向 tmp, 真跑 main():
  [A] 14 指数名称规则命中 → status=ok, track_index_code 正确
  [B] 非 13 指数(含 sz_div 主动留空)→ status=no_track, 字段为空
  [C] 成交额 NaN → fillna(0) → amount=0.0
  [D] 13 个有 include 规则的指数任一 0 命中 → sys.exit(1)
  [E] 产出 JSON 结构/条数/amount round(2) 形状断言

⚠️ 不联网(数据源打桩);不碰真实 data/etf_index_map.json(OUT→tmp)。
⚠️ conftest §④: import 放函数体内。
"""
import importlib
import json
import sys

import pytest


def _mod():
    return importlib.import_module("gen_etf_index_map")


def _df(rows):
    import pandas as pd
    return pd.DataFrame(rows, columns=["代码", "名称", "成交额"])


OK_ROWS = [
    ("510001", "上证指数ETF", 1000.0),
    ("510002", "深证成指ETF", 2000.0),
    ("510003", "沪深300ETF", 3000.0),
    ("510004", "上证50ETF", 4000.0),
    ("510005", "中证500ETF", 5000.0),
    ("510006", "中证1000ETF", 6000.0),
    ("510007", "创业板ETF", 7000.0),
    ("510008", "科创50ETF", 8000.0),
    ("510009", "中证红利ETF", 9000.0),
    ("510010", "红利低波ETF", 10000.0),
    ("510011", "恒生ETF", 11000.0),
    ("510012", "恒生科技ETF", 12000.0),
    ("510013", "恒生中国企业ETF", 13000.0),
    ("510099", "无关主题ETF", 1.5),
    ("510098", "深证红利ETF", float("nan")),
]


def _run_main(m, tmp_path, monkeypatch, rows):
    monkeypatch.setattr(m, "fund_etf_spot_df", lambda: _df(rows))
    monkeypatch.setattr(m, "OUT", tmp_path / "etf_index_map.json")
    m.main()
    return json.loads((tmp_path / "etf_index_map.json").read_text(encoding="utf-8"))


def test_rules_map_all_indices(tmp_path, monkeypatch):
    m = _mod()
    out = _run_main(m, tmp_path, monkeypatch, OK_ROWS)
    assert len(out) == len(OK_ROWS)

    by_code = {c: v for c, v in out.items()}
    expected = {
        "510001": ("sh", "000001", "上证综合指数"),
        "510002": ("sz", "399001", "深证成份指数"),
        "510003": ("hs300", "000300", "沪深300指数"),
        "510004": ("sz50", "000016", "上证50指数"),
        "510005": ("csi500", "000905", "中证500指数"),
        "510006": ("csi1000", "000852", "中证1000指数"),
        "510007": ("cyb", "399006", "创业板指数"),
        "510008": ("kc50", "000688", "科创50指数"),
        "510009": ("csi_div", "000922", "中证红利指数"),
        "510010": ("div_lowvol", "930955", "中证红利低波动指数"),
        "510011": ("hsi", "HSI", "恒生指数"),
        "510012": ("hstech", "HSTECH", "恒生科技指数"),
        "510013": ("hscei", "HSCEI", "恒生中国企业指数"),
    }
    for code, (_iid, idx_code, idx_name) in expected.items():
        row = by_code[code]
        assert row["status"] == "ok", code
        assert row["track_index_code"] == idx_code, code
        assert row["track_index_name"] == idx_name, code
        assert row["track_index_ths_code"] == ""
        assert row["name"]


def test_unknown_and_sz_div_are_no_track(tmp_path, monkeypatch):
    m = _mod()
    out = _run_main(m, tmp_path, monkeypatch, OK_ROWS)
    for code in ("510099", "510098"):
        row = out[code]
        assert row["status"] == "no_track"
        assert row["track_index_code"] == ""
        assert row["track_index_name"] == ""


def test_nan_amount_becomes_zero(tmp_path, monkeypatch):
    m = _mod()
    out = _run_main(m, tmp_path, monkeypatch, OK_ROWS)
    assert out["510098"]["amount"] == 0.0
    assert out["510001"]["amount"] == 1000.0


def test_amount_rounded_2(tmp_path, monkeypatch):
    m = _mod()
    rows = OK_ROWS + [("510020", "沪深300ETF", 1234.5678)]
    out = _run_main(m, tmp_path, monkeypatch, rows)
    assert out["510020"]["amount"] == 1234.57


def test_empty_index_hits_exit1(tmp_path, monkeypatch):
    m = _mod()
    monkeypatch.setattr(m, "fund_etf_spot_df", lambda: _df([("510099", "无关主题ETF", 1.0)]))
    monkeypatch.setattr(m, "OUT", tmp_path / "etf_index_map.json")
    with pytest.raises(SystemExit) as ei:
        m.main()
    assert ei.value.code == 1


def test_output_json_shape(tmp_path, monkeypatch):
    m = _mod()
    out = _run_main(m, tmp_path, monkeypatch, OK_ROWS)
    for row in out.values():
        assert set(row.keys()) == {
            "name", "track_index_name", "track_index_code",
            "track_index_ths_code", "amount", "status",
        }
        assert row["status"] in ("ok", "no_track")