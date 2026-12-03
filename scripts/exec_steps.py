#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""exec_steps.py — 行为状态机单源(PRD §6.3),执行器与手动跟单工具共用。

背景(批 3a G8,2026-12-03):
    自动执行器 ``scripts/nextday_exec.py`` 与手动跟单工具
    ``docs/auto-trade/scripts/nextday_exec_manual.py`` 必须使用同一套状态流转白名单与
    ``_history`` 口径,不能在两处各存一份(两套白名单漂移 = 状态机分叉,§22 一致性)。
    本模块是该事实的唯一副本:只放「状态字典 + 流转校验 + 原子读写」,不含任何业务决策。

状态机(PRD §6.3):
    pending / submitted / filled / partial_filled / cancelled / tailback / skipped / done / failed
    cancel_failed(2026-12-03 复审 N2):风控拒单后撤原委托失败 → 待对账处理(3b 接住)
    partial(2026-12-03 复审 N1-partial):真实券商 Entrust 状态族里的「部分成交」写法;
        本模块统一归一到 canonical ``partial_filled``(见 ``STATUS_ALIASES``),同时保留
        同名流转白名单,供未经 ``load_doc`` 归一的历史文档/手动工具安全流转。
"""
from __future__ import annotations

import json
import os
import tempfile
from collections import deque
from pathlib import Path
from typing import Any, Iterable, Mapping

STATUS_TEXT: dict[str, str] = {
    "pending": "待执行", "submitted": "已挂单", "filled": "已成交",
    "partial_filled": "部分成交", "partial": "部分成交(兼容)",
    "cancelled": "已撤销", "tailback": "已兜底",
    "skipped": "已跳过", "done": "已完成", "failed": "执行失败",
    "cancel_failed": "撤单失败(待对账)",
}

# 状态别名(2026-12-03 复审 N1-partial):真实券商/历史文档可能写 ``partial``;
# 语义与 canonical ``partial_filled`` 完全一致,读写统一归一到后者。
STATUS_ALIASES: dict[str, str] = {"partial": "partial_filled"}


def canonical_status(status: Any) -> str:
    """把状态别名归一到 canonical 名字(未知状态原样返回,不吞掉)。"""
    text = str(status or "")
    return STATUS_ALIASES.get(text, text)

# 允许流转白名单(§6.3 状态机); 空集 = 终态。
TRANSITIONS: dict[str, set[str]] = {
    "pending": {"submitted", "skipped"},
    "submitted": {"filled", "partial_filled", "cancelled", "skipped", "failed", "cancel_failed"},
    "partial_filled": {"filled", "cancelled", "tailback", "skipped", "failed", "cancel_failed"},
    # partial 与 partial_filled 同语义(别名):保留同名白名单,防未经 load_doc 归一的历史行非法流转。
    "partial": {"filled", "cancelled", "tailback", "skipped", "failed", "cancel_failed"},
    "cancelled": {"tailback", "skipped", "failed"},
    "tailback": {"done", "failed"},
    "filled": {"done"},
    "skipped": set(), "failed": set(), "done": set(), "cancel_failed": set(),
}


class StateTransitionError(ValueError):
    """非法状态流转(目标不在白名单可达路径内)。"""

    def __init__(self, from_status: str, to_status: str, allowed: Iterable[str] | None = None) -> None:
        self.from_status = from_status
        self.to_status = to_status
        self.allowed = sorted(allowed or ())
        super().__init__(
            f"非法流转 {from_status} -> {to_status}(白名单={self.allowed or '终态'})"
        )


def transition_path(from_status: str, to_status: str) -> list[str] | None:
    """返回白名单内的最短可达路径(含起止);不可达返回 None。"""
    if from_status == to_status:
        return [from_status]
    if from_status not in TRANSITIONS:
        return None
    queue: deque[tuple[str, list[str]]] = deque([(from_status, [from_status])])
    seen = {from_status}
    while queue:
        cur, path = queue.popleft()
        for nxt in TRANSITIONS.get(cur, set()):
            if nxt == to_status:
                return path + [nxt]
            if nxt not in seen:
                seen.add(nxt)
                queue.append((nxt, path + [nxt]))
    return None


def _apply_one_hop(
    step: dict[str, Any],
    to_status: str,
    *,
    actor: str,
    note: str,
    now: str,
    is_final: bool,
    price: float | None = None,
    shares: float | int | None = None,
    extra_fields: Mapping[str, Any] | None = None,
) -> None:
    history = step.get("_history")
    if not isinstance(history, list):
        history = []
    history.append({"from": step.get("status"), "to": to_status, "at": now,
                    "note": note or "", "actor": actor})
    step["_history"] = history
    step["status"] = to_status
    step["status_text"] = STATUS_TEXT.get(to_status, to_status)
    step["updated_at"] = now
    if is_final:
        if price is not None:
            step["actual_price"] = price
        if shares is not None:
            step["actual_shares"] = shares
        if note:
            step["remark"] = note
        if extra_fields:
            step.update(dict(extra_fields))


def apply_transition(
    step: dict[str, Any],
    to_status: str,
    *,
    actor: str,
    note: str = "",
    now: str,
    price: float | None = None,
    shares: float | int | None = None,
    extra_fields: Mapping[str, Any] | None = None,
) -> list[str]:
    """**单跳**流转(严格按白名单:目标必须是当前状态直接允许的下一状态)。

    与手动跟单工具原语义一致(只认白名单直接成员,不自动跨跳)。
    非法流转抛 StateTransitionError(绝不静默改状态)。
    """
    old = str(step.get("status") or "")
    allowed = TRANSITIONS.get(old, set())
    if to_status not in allowed:
        raise StateTransitionError(old, to_status, allowed)
    _apply_one_hop(step, to_status, actor=actor, note=note, now=now, is_final=True,
                   price=price, shares=shares, extra_fields=extra_fields)
    return [old, to_status]


def advance_to(
    step: dict[str, Any],
    to_status: str,
    *,
    actor: str,
    note: str = "",
    now: str,
    price: float | None = None,
    shares: float | int | None = None,
    extra_fields: Mapping[str, Any] | None = None,
) -> list[str]:
    """沿白名单最短路径逐跳推进到 to_status(自动执行器用;每跳都必须是白名单直接成员)。

    例:place 阶段 mock 直接成交 pending→filled,实际记 pending→submitted→filled 两条 _history。
    非法/不可达抛 StateTransitionError。
    """
    old = str(step.get("status") or "")
    path = transition_path(old, to_status)
    if path is None:
        raise StateTransitionError(old, to_status, TRANSITIONS.get(old, set()))
    for nxt in path[1:]:
        _apply_one_hop(step, nxt, actor=actor, note=note, now=now,
                       is_final=(nxt == to_status), price=price, shares=shares,
                       extra_fields=extra_fields)
    return path


def load_doc(path: str | Path) -> dict[str, Any]:
    """读步骤文档;缺文件返回空骨架。顶层 ``date`` 回填到缺省行(手动工具历史口径)。"""
    p = Path(path)
    if p.exists():
        with open(p, encoding="utf-8") as f:
            doc = json.load(f)
        if not isinstance(doc, dict):
            raise ValueError(f"steps 文档不是 JSON 对象: {p}")
    else:
        doc = {"schema_version": "v1", "steps": []}
    doc.setdefault("schema_version", "v1")
    doc.setdefault("steps", [])
    doc.setdefault("events", [])
    doc_date = doc.get("date")
    for st in doc["steps"]:
        if isinstance(st, dict) and st.get("date") is None and doc_date:
            st["date"] = doc_date
        if isinstance(st, dict) and str(st.get("status") or "") in STATUS_ALIASES:
            # N1-partial:别名归一(canonical 化)。同一语义状态,不是一次流转,故不写 _history;
            # 下次落盘即以 canonical 名字持久化。
            st["status"] = canonical_status(st.get("status"))
            st["status_text"] = STATUS_TEXT.get(st["status"], st["status"])
    return doc


def atomic_write_json(path: str | Path, payload: Any) -> None:
    """同目录临时文件 + fsync + os.replace,防半截 JSON(数据产物原子写铁律)。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_doc(path: str | Path, doc: dict[str, Any]) -> None:
    atomic_write_json(path, doc)


def find_step(
    doc: Mapping[str, Any],
    date: str,
    seq: int,
    etf_code: str | None = None,
) -> dict[str, Any] | None:
    """按 date+seq(+etf_code)定位行为行。"""
    for st in doc.get("steps", []):
        if not isinstance(st, dict):
            continue
        if str(st.get("date")) != str(date) or st.get("seq") != seq:
            continue
        if etf_code is not None and str(st.get("etf_code")) != str(etf_code):
            continue
        return st
    return None


def append_event(doc: dict[str, Any], event: Mapping[str, Any]) -> None:
    """追加一条审计事件(append-only,不覆盖历史)。"""
    events = doc.get("events")
    if not isinstance(events, list):
        events = []
    events.append(dict(event))
    doc["events"] = events


_EVENT_IDENTITY_KEYS = ("date", "etf", "seq", "at", "stage", "from", "to", "path")


def _event_key(event: Mapping[str, Any]) -> tuple[str, ...]:
    """事件去重键:date+etf+seq 身份前缀 + at/stage/from/to/path 区分同一步的多跳。

    同一步(同 date+etf+seq)在一日内会有多条事件(place 的 pending→submitted、
    confirm 的 submitted→filled…),只按 date+etf+seq 去重会把真实流转吞掉。
    """
    return tuple(str(event.get(k) if event.get(k) is not None else "") for k in _EVENT_IDENTITY_KEYS)


def merge_doc_extras(doc: dict[str, Any], existing_docs: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """把既有 steps 文档的「非 steps/schema_version」顶层键合并回 doc(生成器落盘前调用)。

    背景(批 3a 审查 F5):executor 往 ``doc.events`` 追加审计事件(append-only),但生成器
    每日重建 steps 文档时只保留 schema_version+steps,下一次生成即把 events 抹掉。本函数
    保留既有 events(按事件键去重合并,只追加不覆盖)以及其它未知顶层键(如 date)。
    """
    merged_events: list[dict[str, Any]] = []
    seen: set[tuple[str, ...]] = set()

    def _add(event: Any) -> None:
        if not isinstance(event, Mapping):
            return
        key = _event_key(event)
        if key in seen:
            return
        seen.add(key)
        merged_events.append(dict(event))

    for existing in existing_docs or []:
        if not isinstance(existing, Mapping):
            continue
        for key, value in existing.items():
            if key in ("schema_version", "steps"):
                continue
            if key == "events":
                if isinstance(value, list):
                    for event in value:
                        _add(event)
            else:
                doc.setdefault(key, value)
    for event in doc.get("events") or []:
        _add(event)
    if merged_events:
        doc["events"] = merged_events
    elif "events" not in doc:
        doc["events"] = []
    return doc