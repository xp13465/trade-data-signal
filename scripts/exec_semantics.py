#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""exec_semantics.py — 模拟交易「成交语义契约」单一事实源(2026-12-05 仿真保真度根治)。

背景(实测, docs/auto-trade/execution-semantics-contract.md):
  159103 20261203: 开盘 0.600, buy_fill 触发 09:50, 账本记 0.600@09:30(open),
  但 09:50 时点 5 分钟 bar(标签 09:50)open=0.615/low=0.613/high=0.617 ——
  「09:50 成交」实际不可能以 0.600 成交。用户拍板: 模拟交易核心=仿真且真实可成交。

本模块是三模式的**唯一权威定义**, 被以下消费方 import(不许复制副本, §22 一致性):
  - scripts/sim_fill_engine.py(撮合引擎按契约执行)
  - scripts/sim_trade_trigger.py(buy_fill/sell_order/settle 按契约写账本)
  - scripts/check_sim_fill_feasibility.py(机检按契约判时点/口径一致性)
  - scripts/tests/test_sim_exec_fidelity_20261205.py(契约被测试断言)

bar 时间口径(2026-12-05 实测+调研报告 /tmp/research-950-entry-price-20261205.md §四定标 B1):
  bar 标签 = **bar 结束时间**(腾讯/新浪分钟线惯例): 首个 bar 标签 09:35 聚合
  09:30:00-09:34:59(其 open=日开盘), bar「09:50」聚合 09:45:00-09:49:59。
  quote_at_action 取**该时点最后一笔成交价**(B1 口径, 159103 2026-12-03 → 0.617,
  即 bar「09:50」的 close=09:45-09:50 最后一笔; 不是 bar open 0.615):
    ① 有 1 分钟 bar → 取「标签 <= 声称成交时点」的最后一根 1 分钟 bar 的 close;
    ② 仅 5 分钟 bar → 取「标签 == 声称成交时点」的 bar 的 close;
    ③ 成交价必须落在该 bar [low, high](区间外=unfillable 拒绝)。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

# 模式名(账本 execution_mode 列的合法值)
MODE_QUOTE_AT_ACTION = "quote_at_action"
MODE_OPEN_0930 = "open_0930"
MODE_LIMIT_OPEN_FALLBACK_1455 = "limit_open_fallback_1455"

# 代码默认模式(用户 2026-12-04 拍板: 模拟交易按可成交口径)。
# 运行时可被 ①--exec-mode CLI ②环境变量 SIM_EXEC_MODE ③data/sim_exec_config.json
# 的 execution_mode 键覆盖(不改生产 data/auto_exec.json —— 那是 nextday_exec 链的配置)。
DEFAULT_EXEC_MODE = MODE_QUOTE_AT_ACTION

# 模式配置键的读取优先级里, 环境变量名
EXEC_MODE_ENV = "SIM_EXEC_MODE"
# 模式配置键(可选 JSON 文件; 缺省不存在 → 用 DEFAULT_EXEC_MODE)
EXEC_MODE_CONFIG_FILENAME = "sim_exec_config.json"

# 账本 sim_trade_fill.price_source 的合法值(价格可追溯源)
PRICE_SOURCES = (
    "bars_json",          # --bars-json 显式注入的分钟 bar(测试/离线)
    "sina_5m_bar",        # 新浪 5 分钟线 HTTP 实拉(生产 quote_at_action 默认源)
    "spot_open",          # fund_etf_spot_em「开盘价」列(open_0930 旧链路)
    "prices_json_override",  # --prices-json 显式注入价(测试/人工; 无 bar ⇒ 不可核区间)
    "etf_daily_open",     # settle 漏跑补写/兜底(etf_daily 开盘价, 第二来源)
    "etf_daily_close",    # settle 收盘结算卖出(etf_daily close)
)

# 可行性状态(feasibility_status 列)
FEASIBILITY_OK = "ok"                    # bar 区间核对通过(price ∈ [low, high])
FEASIBILITY_UNVERIFIED_NO_BAR = "unverified_no_bar"  # 无 bar, 无法核对(显式, 不冒充 ok)
FEASIBILITY_VERIFIED = "verified"        # 22:50 settle 独立 bar 复核通过
FEASIBILITY_INFEASIBLE = "infeasible"   # 越界(绝不该写成交; 仅机检标记历史坏行用)

# 三模式契约本体(单一事实源; 每键含义见模块 docstring + 契约文档)
EXEC_MODES: dict[str, dict[str, Any]] = {
    MODE_QUOTE_AT_ACTION: {
        "trigger_time": "09:50",        # buy_fill 阶段定时器运行时点
        "decision_time": "09:50",      # 决策时点(信号在 T 日 22:45 已定格, 此处只执行)
        "price_time": "09:50",         # 价格所属时点 = bar 标签时间
        "fill_time": "09:50",          # 声称成交时点(账本/展示)
        "order_type": "market",
        "limit_rule": None,
        "fallback_rule": "缺分钟 bar = 显式 data_missing 不成交(等 22:50 settle 第二来源), "
                         "绝不拿开盘价冒充 09:50 可成交价",
        "price_source": "sina_5m_bar / bars_json / prices_json_override",
        "price_kind": "intraday",
        "bar_time_semantics": "bar 标签=结束时间; 取该时点最后一笔: 1 分钟 bar(标签<=时点)"
                              "最后一根的 close, 否则「标签==时点」5 分钟 bar 的 close(B1 口径)",
        "sell_variant": {               # 卖出(D+10)同口径
            "trigger_time": "14:55", "price_time": "14:55", "fill_time": "14:55",
            "fallback_rule": "缺 bar = data_missing 不成交(等 22:50 close 结算兜底)",
        },
    },
    MODE_OPEN_0930: {
        "trigger_time": "09:50",        # 仍是 09:50 跑(定时器不变), 但成交语义是 09:30
        "decision_time": "09:30",       # 语义上的挂单时点
        "price_time": "09:30",
        "fill_time": "09:30",           # UI 必须显示「按 09:30 开盘价」, 不得显示成 9:50 成交
        "order_type": "market",
        "limit_rule": None,
        "fallback_rule": "开盘价取不到 = fill_failed(等 settle etf_daily 补写)",
        "price_source": "spot_open / etf_daily_open",
        "price_kind": "open",
        "bar_time_semantics": "价格=当日开盘价; bar 校验用覆盖 09:30 的 bar(5 分钟线首 bar 标签 09:35)",
    },
    MODE_LIMIT_OPEN_FALLBACK_1455: {
        "trigger_time": "09:50",
        "decision_time": "09:30",       # 语义上 09:30 挂限价单
        "price_time": "动态(09:30 开盘价 / 回落 bar 标签 / 14:55)",
        "fill_time": "动态(成交 bar 标签 / 14:55 兜底)",
        "order_type": "limit@open",
        "limit_rule": "09:30 以开盘价挂限价买单; 之后首个 low<=limit 的 bar 成交, "
                      "成交价=bar 内实际可成交价 min(limit, bar.open)(≤ limit 且恒在该 bar "
                      "[low, high] 内; bar 低开跳空按 bar.open 更优价, 盘中触及按 limit; "
                      "2026-12-05 返修 F2 —— 不记 bar 区间外的挂单价, settle 复核可 verified)",
        "fallback_rule": "到 14:55 仍未成交 → 按 14:55 bar 可成交价市价兜底",
        "price_source": "sina_5m_bar / bars_json",
        "price_kind": "intraday",      # 回落成交/兜底都按 bar 可成交价记 intraday
        "bar_time_semantics": "回落判定扫 09:30 之后全部 bar 的 low; 成交价=min(limit, 成交 bar 的 open); "
                              "兜底取「标签==14:55」bar 的 close(B1 同口径: 该时点最后一笔)",
        # 子假设参数(不硬编码, 由 CLI/配置传):
        #   fill_on_submit=True  → 挂单即成交(开盘价单在 09:30 即视为成交 @open)
        #   fill_on_submit=False → 仅回落后成交(low<=limit 才成交; 14:55 未触发则市价兜底)
        "params": {"fill_on_submit": False},
    },
}


def validate_mode(name: str) -> str:
    """校验模式名; 未知模式抛 ValueError(fail-closed, 不许静默回退默认)。"""
    if name not in EXEC_MODES:
        raise ValueError(
            f"未知执行模式 {name!r}; 合法值: {sorted(EXEC_MODES)}")
    return name


def mode_spec(name: str) -> dict[str, Any]:
    return EXEC_MODES[validate_mode(name)]


def describe_mode(name: str) -> str:
    """人读一句话描述(UI/日志/文档用)。"""
    spec = mode_spec(name)
    if name == MODE_QUOTE_AT_ACTION:
        return ("成交时点现价口径: 在声称成交时点取该时点最后一笔成交价"
                "(1 分钟 bar 最后一根 close, 否则「标签==时点」5 分钟 bar 的 close, B1 口径), "
                "价格必须落在该 bar [low,high]")
    if name == MODE_OPEN_0930:
        return (f"开盘价口径: {spec['fill_time']} 以当日开盘价成交"
                f"(price_kind=open, 显式标注, 不冒充 {spec['trigger_time']} 成交)")
    return ("开盘价限价+尾盘兜底: 09:30 以开盘价挂限价买单, 回落后按 bar 内实际可成交价成交"
            "(min(limit, bar.open), ≤ 限价且恒在 bar 区间内), "
            "14:55 未成交按可成交价市价兜底")


def _config_path(data_dir: str | None) -> Path | None:
    if not data_dir:
        return None
    return Path(data_dir) / EXEC_MODE_CONFIG_FILENAME


def resolve_exec_mode(cli_value: str | None = None,
                      env: dict[str, str] | None = None,
                      data_dir: str | None = None) -> str:
    """解析生效模式。优先级: CLI --exec-mode > 环境变量 SIM_EXEC_MODE >
    data/sim_exec_config.json 的 execution_mode 键 > 代码默认 quote_at_action。

    配置文件里非法值 = ValueError fail-closed(不静默回退, §23.11)。
    """
    if cli_value:
        return validate_mode(cli_value)
    env_map = dict(os.environ if env is None else env)
    env_value = (env_map.get(EXEC_MODE_ENV) or "").strip()
    if env_value:
        return validate_mode(env_value)
    path = _config_path(data_dir)
    if path and path.exists():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"执行模式配置损坏: {path}: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError(f"执行模式配置不是 JSON 对象: {path}")
        value = payload.get("execution_mode")
        if value is not None and str(value).strip():
            return validate_mode(str(value).strip())
    return DEFAULT_EXEC_MODE
