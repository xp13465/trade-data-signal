"""监控卡「MA3连3日」过滤开关(2026-12-03) — 纯函数 + 源码形状/接线断言, 不碰生产 I/O。

验收点(任务书):
  ① 后端过滤正确: ma3=="hit" 剔除, miss/na/空 保留; A/F/G 模式过滤不误伤。
  ② 实盘侧: 同(信号日+标的+信号)回测成交 ma3=hit → 该实盘信号剔除; 无对应成交=不可判=保留。
  ③ 数据缺失回退: 实盘为空/回测为空时 _compute_bank 不裸崩(actual_daily 空数组)。
  ④ 接线: load_trades 读第 28 列 ma3; ext 文件挂 ma3 bank; 前端独立键 tds_overfit_ma3 且开/关读对 bank。
  ⑤ 体积: 真实 ext 产物若含 ma3, 断言 < 25MiB(CF Workers 单资源上限)。
"""
import ast
import json
import os
from collections import defaultdict
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
OM = ROOT / "scripts" / "overfit_monitor.py"
APP = ROOT / "static-site" / "app.js"

NAMES = {"filter_trades_by_ma3", "build_ma3_status_index", "filter_actual_by_ma3"}
CONSTANTS = {"AFG_MODES"}


def _load_pure():
    src = OM.read_text(encoding="utf-8")
    nodes = []
    for node in ast.parse(src).body:
        if isinstance(node, ast.FunctionDef) and node.name in NAMES:
            nodes.append(node)
        if isinstance(node, ast.Assign):
            ids = {n.id for target in node.targets for n in ast.walk(target) if isinstance(n, ast.Name)}
            if ids & CONSTANTS:
                nodes.append(node)
    ns = {"defaultdict": defaultdict}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(OM), "exec"), ns)
    return ns


NS = _load_pure()


def _trade(ma3, mode="G", iid="sh", sig="buy"):
    return {"signal": sig, "index_id": iid, "ma3": ma3, "mode": mode}


def test_hit_dropped_miss_na_empty_kept():
    trades = {
        "20260105": [_trade("hit"), _trade("miss"), _trade("na"), _trade(""), _trade(None)],
        "20260106": [_trade("HIT"), _trade(" Hit ")],
    }
    out = NS["filter_trades_by_ma3"](trades)
    assert [t["ma3"] for t in out["20260105"]] == ["miss", "na", "", None]
    assert "20260106" not in out  # 大小写/空白归一后仍是 hit
    # 极端值: 全部 hit → 空 bank(不保留空日期键)
    assert NS["filter_trades_by_ma3"]({"20260107": [_trade("hit")]}) == {}


def test_mode_filter_keeps_afg_contract():
    trades = {"20260105": [_trade("miss", "A"), _trade("miss", "F"), _trade("hit", "G"), _trade("miss", "B")]}
    out = NS["filter_trades_by_ma3"](trades, mode_filt=["A", "F", "G"])
    assert [t["mode"] for t in out["20260105"]] == ["A", "F"]


def test_actual_filtered_by_same_trade_ma3_status():
    trades = {
        "20260105": [_trade("hit", iid="a", sig="buy"), _trade("miss", iid="b", sig="buy"), _trade("na", iid="c", sig="buy")],
        "20260106": [_trade("hit", iid="d", sig="buy_special")],
    }
    idx = NS["build_ma3_status_index"](trades)
    actual = {
        "20260105": [{"index_id": "a", "signal": "buy"}, {"index_id": "b", "signal": "buy"},
                     {"index_id": "c", "signal": "buy"}, {"index_id": "x", "signal": "buy"}],
        "20260106": [{"index_id": "d", "signal": "buy_special"}, {"index_id": "d", "signal": "sell"}],
    }
    out = NS["filter_actual_by_ma3"](actual, idx)
    assert [(s["index_id"], s["signal"]) for s in out["20260105"]] == [("b", "buy"), ("c", "buy"), ("x", "buy")]
    # sell 无对应成交 → 不可判保留
    assert [(s["index_id"], s["signal"]) for s in out["20260106"]] == [("d", "sell")]


def test_load_trades_reads_ma3_column_and_schema_index():
    # 单一事实源 TRADE_FIELDS 第 28 列 = ma3(与 signal_kelly_backtest 同源)
    src = (ROOT / "scripts" / "signal_kelly_backtest.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fields = None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "TRADE_FIELDS" for t in node.targets):
            fields = ast.literal_eval(node.value)
            break
    assert fields and len(fields) == 28 and fields[27] == "ma3"
    assert '"ma3": tr[IDX["ma3"]]' in OM.read_text(encoding="utf-8")


def test_ext_mounts_ma3_bank_and_config():
    src = OM.read_text(encoding="utf-8")
    assert '"ma3": bank_ma3' in src
    assert '"ma3_filter"' in src and "overfit_monitor_ext.json#ma3" in src
    # 默认路径零变化: 主文件仍挂原始 bank; filtered 仍挂 bank_filt; ma3 只进 ext。
    assert 'out["accuracy"] = bank_raw["accuracy"]' in src
    assert 'out["filtered"] = bank_filt' in src
    assert 'out["ma3"]' not in src


def test_frontend_independent_switch_and_bank_read():
    src = APP.read_text(encoding="utf-8")
    assert 'tds_overfit_ma3' in src
    assert 'data-overfit-ma3' in src
    # 开: 优先读后端 ma3 bank; 关: 走原逻辑(下面仍有 K/filtered/raw 分支)
    bank_fn = src[src.index("function _ovBank()"):]
    bank_fn = bank_fn[:bank_fn.index("function _ovNeedsExtBank()")]
    assert "if (_ovMa3) return _overfitData.ma3 || null;" in bank_fn
    assert "_overfitData.filtered || _overfitData" in bank_fn
    # 失败/非当日: 自动关闭开关, 不画旧/错图
    assert "已自动关闭" in src


def test_frontend_ovbank_switching_behavior_with_node():
    """真实执行 app.js 的 _ovBank 闭包: 开=读 ma3 bank, 关=走既有 filtered/raw/K 分支。"""
    import subprocess
    script = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[1], 'utf8');
const a = src.indexOf('function _ovBank()');
const b = src.indexOf('function _ovNeedsExtBank()');
if (a < 0 || b < 0) throw new Error('_ovBank 未找到');
const fn = src.slice(a, b);
const f = new Function('_overfitData','_overfitState','_ovFade','_ovModeId','_ovMa3','_ovAggregateRecent',
  fn + '\nreturn _ovBank();');
const data = { tag: 'RAW', filtered: { tag: 'FILT' }, ma3: { tag: 'MA3' }, by_k: { '2': { tag: 'K2' } } };
const st = { k: null };
function run(d, s, fade, mode, ma3) { return f(d, s, fade, mode, ma3, () => null); }
const assert = require('assert');
assert.strictEqual(run(data, st, true, 'p8', true).tag, 'MA3');       // 开 → ma3
assert.strictEqual(run(data, st, true, 'p8', false).tag, 'FILT');     // 关+降亏开 → filtered(原逻辑)
assert.strictEqual(run(data, st, false, 'p8', false).tag, 'RAW');     // 关+降亏关 → raw
assert.strictEqual(run(data, { k: 2 }, false, 'p8', false).tag, 'K2');// 关+K档 → by_k
assert.strictEqual(run({ tag: 'RAW' }, st, true, 'p8', true), null);  // 开但数据缺失 → null(不画错图)
console.log('OVBANK_OK');
"""
    r = subprocess.run(["node", "-e", script, str(APP)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert "OVBANK_OK" in r.stdout


def _compute_bank_ns():
    # 复用既有 assessment 测试的函数装载器(避免重复维护 AST 白名单)
    from test_overfit_assessment_20261107 import NS as ASSESS_NS
    return ASSESS_NS


def test_compute_bank_empty_actual_no_crash():
    ns = _compute_bank_ns()
    trade = {
        "signal": "buy", "index_id": "sh", "return_pct": 1.0, "mode": "G",
        "market_state": "bull", "rating": "high", "track_score": 1.0, "quad": "q",
        "ma3": "miss",
    }
    bank = ns["_compute_bank"]({}, {}, {"20260105": [trade]}, {}, "20260105")
    assert bank["accuracy"]["actual_daily"] == []
    assert "risk_score" in bank["overfit"]["current"]


def test_ext_volume_under_cf_limit_when_real_data_present():
    ext = ROOT / "static-site" / "data" / "overfit_monitor_ext.json"
    if not ext.exists():
        pytest.skip("生产产物不在本机(static-site/data 已 gitignore)")
    data = json.loads(ext.read_text(encoding="utf-8"))
    if "ma3" not in data:
        pytest.skip("ext 产物为 MA3 上线前旧版(下一次 21:40 打点后含 ma3)")
    size = os.path.getsize(ext)
    assert size < 25 * 1024 * 1024, f"ext 含 ma3 后 {size} 字节, 超过 CF Workers 单资源 25MiB 上限"