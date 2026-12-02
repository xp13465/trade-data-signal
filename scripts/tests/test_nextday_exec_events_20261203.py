# -*- coding: utf-8 -*-
"""批 3a 审查 F5:executor 追加的 doc.events 必须跨生成器重建保留(append-only)。

背景:/tmp/review-report-sim-batch3a.md F5 —— nextday_plan_generator 每次落盘只重建
schema_version+steps,把 executor 写进 auto_trade_steps.json 的 events 抹掉。修复 =
生成器落盘前调用 exec_steps.merge_doc_extras 把既有 events(按事件键去重)合并回来。

红线:纯内存/ tmp_path,不 import 重模块(生成器只做源码静态断言,§18 L50)。
"""
from __future__ import annotations

from pathlib import Path

from exec_steps import load_doc, merge_doc_extras, save_doc

REPO = Path(__file__).resolve().parents[2]
GEN_SRC = REPO / "scripts" / "nextday_plan_generator.py"

EVENT_1 = {"at": "2026-09-07 09:15:00", "stage": "place", "date": "20260907",
           "etf": "159023", "seq": 1, "from": "pending", "to": "submitted",
           "path": ["pending", "submitted"], "note": "已挂限价单"}
EVENT_2 = {"at": "2026-09-07 09:26:00", "stage": "confirm", "date": "20260907",
           "etf": "159023", "seq": 1, "from": "submitted", "to": "filled",
           "path": ["submitted", "filled"], "note": "已成交"}
EVENT_3 = {"at": "2026-09-07 15:05:00", "stage": "summary", "date": "20260907",
           "etf": "159023", "seq": 1, "from": "filled", "to": "done",
           "path": ["filled", "done"], "note": "买入完成"}


def test_merge_preserves_events_roundtrip(tmp_path):
    doc = {"schema_version": "v1", "steps": [{"date": "20260908", "seq": 1, "status": "pending"}]}
    existing = [{"schema_version": "v1", "steps": [], "events": [EVENT_1, EVENT_2]}]
    merge_doc_extras(doc, existing)
    assert doc["events"] == [EVENT_1, EVENT_2]
    # 落盘 → 重新读回,events 仍在(模拟下次生成前的磁盘状态)
    path = tmp_path / "auto_trade_steps.json"
    save_doc(path, doc)
    assert load_doc(path)["events"] == [EVENT_1, EVENT_2]


def test_merge_dedupes_events_and_keeps_new_ones():
    # 两树文档各有同一批事件(重复),另有一条新事件:结果去重且顺序「既有在前、新增在后」
    doc = {"schema_version": "v1", "steps": [], "events": [EVENT_2, EVENT_3]}
    existing = [{"schema_version": "v1", "steps": [], "events": [EVENT_1, EVENT_2]},
                {"schema_version": "v1", "steps": [], "events": [EVENT_2]}]
    merge_doc_extras(doc, existing)
    assert doc["events"] == [EVENT_1, EVENT_2, EVENT_3]


def test_merge_keeps_same_step_multiple_transitions():
    # 同 date+etf+seq 的多跳事件(真实流转)不得被去重吞掉
    doc = {"schema_version": "v1", "steps": []}
    merge_doc_extras(doc, [{"events": [EVENT_1, EVENT_2]}])
    assert len(doc["events"]) == 2


def test_merge_preserves_unknown_top_level_keys():
    doc = {"schema_version": "v1", "steps": []}
    merge_doc_extras(doc, [{"schema_version": "v2", "steps": [], "date": "20260907",
                            "events": [EVENT_1]}])
    assert doc["date"] == "20260907"
    assert doc["schema_version"] == "v1"  # schema 由调用方决定,不被既有文档覆盖
    assert doc["events"] == [EVENT_1]


def test_merge_without_existing_docs_keeps_empty_events():
    doc = {"schema_version": "v1", "steps": []}
    merge_doc_extras(doc, [])
    assert doc["events"] == []


def test_generator_wires_merge_doc_extras():
    """源码形状守卫:生成器必须真的调用 merge_doc_extras(不是只 import)。"""
    source = GEN_SRC.read_text(encoding="utf-8")
    assert "from exec_steps import merge_doc_extras" in source
    assert "merge_doc_extras(steps_doc, _existing_step_docs)" in source
    # 落盘仍是 steps_changed 分支写 steps_doc(修复不改写盘条件)
    assert "if steps_changed:" in source