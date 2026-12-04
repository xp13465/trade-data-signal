#!/usr/bin/env python3
"""test_lhb_rzhb_skip_deploy_20261203.py — 龙虎榜/两融兜底轮「无变化不重复 deploy」自测。

覆盖（对应 docs/ops/lhb-rzhb-guard-20261203.md，形态与期货守卫自测同构）:
  ① 纯判定函数 decide(): 内容一致且已成功部署 → 跳过; 内容变化 / 产物缺失 /
     状态缺失 / 产物晚于成功时间 → 需要 deploy。
  ② 易变字段剔除: 仅 collected_at / collect_health / signals_meta / _fx_activation
     不同（数据面一致）→ 仍跳过; 数据面（today.metrics 等）变化 → 需要 deploy。
  ②' a-stock-all 受管指标序列（审查 F1 回归）: overview 完全不变、仅 lhb_inst_net 序列变化
     → 仍必须 deploy; 磁盘缺该产物/缺该指标 → deploy; 磁盘带非受管指标不影响跳过。
  ③ 真实 DB → 载荷 的端到端: 临时沙箱建库 + 现算 overview 载荷写盘, 跑
     check_lhb_rzhb_deploy_needed.py 子进程, 断言「无变化 → exit 0」「改一行 → exit 1」
     「产物晚于 last_success_at（模拟 export 写完但 push 失败）→ exit 1」。
  ④ lhb_backfill.sh / rzhb_backfill.sh 接线: 沙箱桩掉 python/deploy.sh, 断言判定 exit 0 时
     **不调用 deploy.sh**、判定 exit 1 时**调用 deploy.sh**（各带自身链名）；逃生开关强制 deploy。

隔离: 全部临时目录（临时 DB / 临时 static-site/data / 临时 state 文件）, 不碰生产库,
不跑 export/deploy 真链路, 零外发。
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent
REPO_ROOT = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))

import check_lhb_rzhb_deploy_needed as guard  # noqa: E402

HELPER = SCRIPTS / "check_lhb_rzhb_deploy_needed.py"
LHB_BACKFILL = SCRIPTS / "lhb_backfill.sh"
RZHB_BACKFILL = SCRIPTS / "rzhb_backfill.sh"


# ─────────────────────────── ① 纯判定函数 ───────────────────────────

def _write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def _touch_state(path: Path, last_success_at: str) -> None:
    _write_json(path, {"consecutive_fail": 0, "last_success_at": last_success_at})


def _now_str() -> str:
    return datetime.now().strftime(guard.SUCCESS_TS_FMT)


def _overview(sentinel: float = 55.0, *, collected_at: str = "2026-12-03 18:50:00",
              health_level: str = "ok", meta_version: str = "full") -> dict:
    """最小 overview 载荷：数据面（today.metrics/scores）+ 全部易变字段。"""
    return {
        "date": "20261203",
        "collected_at": collected_at,
        "collect_health": {"level": health_level, "items": []},
        "signals_meta": {"version": meta_version,
                         "generated_at": "2026-12-03 18:50",
                         "finalized": True},
        "scores": {"a_sentiment": {"value": sentinel, "date": "20261203"}},
        "today": {
            "scores": {"a_sentiment": {"value": sentinel, "date": "20261203"}},
            "metrics": [{"id": "lhb_count", "name": "龙虎榜上榜家数",
                         "value": 105, "date": "20261203", "source": "akshare"},
                        {"id": "a_fund_margin", "name": "两融余额(沪市融资)",
                         "value": 18888.0, "date": "20261203", "source": "akshare"}],
        },
        "a_sentiment_6m": [{"date": "20261203", "value": sentinel}],
    }


def _series(*, lhb_count=69.0, lhb_inst_net=-8.9146, margin=18888.0) -> dict:
    """受管指标的 a-stock-all 序列载荷（与 export_a_stock 同源形态：metrics[id].data）。"""
    return {"metrics": {
        "lhb_count": {"data": [{"date": "20261201", "value": lhb_count}]},
        "lhb_inst_net": {"data": [{"date": "20261201", "value": lhb_inst_net}]},
        "a_fund_margin": {"data": [{"date": "20261201", "value": margin}]},
    }}


def _disk_a_stock(series: dict) -> dict:
    """模拟真实 a-stock-all.json：每个指标带 name/unit（生产产物比载荷多这些元数据）。"""
    return {"metrics": {mid: {"name": mid, "unit": "x", "data": e["data"]}
                        for mid, e in series["metrics"].items()}}


def _payload(ov: dict, series: dict | None = None) -> dict:
    return {"overview.json": ov, "a-stock-all.json": series if series is not None else _series()}


def _setup(tmp_path: Path, ov: dict, series: dict | None = None) -> tuple[Path, Path]:
    data_dir = tmp_path / "static-site" / "data"
    # 模拟生产磁盘产物（export.write_json 会给受管 JSON 注入 _fx_activation；a-stock 不在受管名单）
    disk = dict(ov)
    disk["_fx_activation"] = "inactive"
    _write_json(data_dir / "overview.json", disk)
    _write_json(data_dir / "a-stock-all.json",
                _disk_a_stock(series if series is not None else _series()))
    state = tmp_path / "data" / "deploy_fail_state.json"
    _touch_state(state, _now_str())
    return data_dir, state


def test_decide_skip_when_identical_and_deployed(tmp_path):
    data_dir, state = _setup(tmp_path, _overview())
    need, lines = guard.decide(_payload(_overview()), data_dir, state)
    assert need is False, lines
    assert any("overview.json" in x and "✓" in x for x in lines)
    assert any("deploy-state" in x and "✓" in x for x in lines)


def test_decide_skip_when_only_volatile_fields_differ(tmp_path):
    """易变字段（采集时间/健康度/信号定稿态/FX 标记）不同不算内容变化。"""
    disk_ov = _overview(collected_at="2026-12-03 18:50:00", health_level="warn",
                        meta_version="full")
    data_dir, state = _setup(tmp_path, disk_ov)
    now_ov = _overview(collected_at="2026-12-03 21:20:00", health_level="ok",
                       meta_version="evening")
    need, lines = guard.decide(_payload(now_ov), data_dir, state)
    assert need is False, lines


def test_decide_deploy_when_metric_changed(tmp_path):
    data_dir, state = _setup(tmp_path, _overview(sentinel=55.0))
    need, lines = guard.decide(_payload(_overview(sentinel=56.0)), data_dir, state)
    assert need is True, lines
    assert any("overview.json" in x and "✗" in x for x in lines)


def test_decide_deploy_when_artifact_missing(tmp_path):
    ov = _overview()
    data_dir = tmp_path / "static-site" / "data"
    _write_json(data_dir / "overview.json", ov)
    (data_dir / "overview.json").unlink()
    state = tmp_path / "data" / "deploy_fail_state.json"
    _touch_state(state, _now_str())
    need, lines = guard.decide(_payload(ov), data_dir, state)
    assert need is True
    assert any("产物不存在" in x for x in lines)


def test_decide_deploy_when_only_a_stock_series_changed(tmp_path):
    """审查 F1 回归: overview 完全不变, 仅 a-stock-all 的 lhb_inst_net 序列变化 → 必须 deploy。

    lhb_inst_net 不在 overview 里（无 KPI 卡/无 sparkline），其日序列只随 a-stock-*.json
    发布（前端「龙虎榜·机构」曲线）；修复前这类变化会被守卫漏判跳过。
    """
    data_dir, state = _setup(tmp_path, _overview())  # overview 与磁盘一致
    changed = _series(lhb_inst_net=9.5)              # 只有该指标序列变
    need, lines = guard.decide(_payload(_overview(), changed), data_dir, state)
    assert need is True, lines
    assert any("overview.json" in x and "✓" in x for x in lines), lines  # overview 未变
    assert any("a-stock-all.json" in x and "✗" in x for x in lines), lines
    assert any("lhb_inst_net" in x for x in lines), lines


def test_decide_skip_when_disk_has_extra_unrelated_metrics(tmp_path):
    """真实 a-stock-all.json 带全部指标；只比对受管指标，其它指标存在不影响跳过。"""
    data_dir, state = _setup(tmp_path, _overview())
    disk_path = data_dir / "a-stock-all.json"
    disk = json.loads(disk_path.read_text(encoding="utf-8"))
    disk["metrics"]["a_amount"] = {"name": "成交额", "unit": "亿元",
                                   "data": [{"date": "20261201", "value": 12345.0}]}
    disk["indices"] = {"sh": {"name": "上证指数", "data": []}}
    _write_json(disk_path, disk)
    need, lines = guard.decide(_payload(_overview(), _series()), data_dir, state)
    assert need is False, lines


def test_decide_deploy_when_a_stock_artifact_missing(tmp_path):
    data_dir, state = _setup(tmp_path, _overview())
    (data_dir / "a-stock-all.json").unlink()
    need, lines = guard.decide(_payload(_overview(), _series()), data_dir, state)
    assert need is True, lines
    assert any("a-stock-all.json" in x and "产物不存在" in x for x in lines), lines


def test_decide_deploy_when_guarded_metric_missing_on_disk(tmp_path):
    """磁盘 a-stock-all 缺某个受管指标（旧产物/结构变化）→ 无法确认已上线 → deploy。"""
    data_dir, state = _setup(tmp_path, _overview())
    disk_path = data_dir / "a-stock-all.json"
    disk = json.loads(disk_path.read_text(encoding="utf-8"))
    disk["metrics"].pop("lhb_inst_net")
    _write_json(disk_path, disk)
    need, lines = guard.decide(_payload(_overview(), _series()), data_dir, state)
    assert need is True, lines
    assert any("a-stock-all.json" in x and "lhb_inst_net" in x for x in lines), lines


def test_decide_deploy_when_state_missing(tmp_path):
    data_dir, _ = _setup(tmp_path, _overview())
    need, lines = guard.decide(_payload(_overview()), data_dir,
                               tmp_path / "data" / "nope.json")
    assert need is True
    assert any("部署状态文件不存在" in x for x in lines)


def test_decide_deploy_when_artifact_newer_than_last_success(tmp_path):
    """模拟 export 写完但 git push 失败: 产物 mtime 晚于最近成功时间 → 必须重跑 deploy。"""
    data_dir, state = _setup(tmp_path, _overview())
    old = (datetime.now() - timedelta(days=1)).strftime(guard.SUCCESS_TS_FMT)
    _touch_state(state, old)
    need, lines = guard.decide(_payload(_overview()), data_dir, state)
    assert need is True
    assert any("晚于最近一次成功 deploy" in x for x in lines)


def test_decide_deploy_when_state_corrupt(tmp_path):
    data_dir, state = _setup(tmp_path, _overview())
    state.write_text("{not json", encoding="utf-8")
    need, _ = guard.decide(_payload(_overview()), data_dir, state)
    assert need is True


def test_guarded_metric_ids_use_margin_func_prefix():
    """两融指标按 func 前缀 stock_margin 派生（不做枚举集合），a_fund_margin 必须纳入。

    与 rzhb_backfill.sh 现有语义（stock_margin_sse/szse）一致，且在新增/换源
    （如 stock_margin_bse）时自动纳入，避免守卫与采集脚本两份集合漂移而漏比对新序列。
    """
    cfg = {"metrics": [
        {"id": "lhb_count", "group": "lhb", "enabled": True},
        {"id": "a_fund_margin", "func": "stock_margin_sse", "enabled": True},
        {"id": "a_fund_margin_szse", "func": "stock_margin_szse", "enabled": True},
        {"id": "a_fund_margin_bse", "func": "stock_margin_bse", "enabled": True},  # 未来新源
        {"id": "a_amount", "group": "a_fund", "func": "turnover", "enabled": True},
        {"id": "disabled_margin", "func": "stock_margin_szse", "enabled": False},
    ]}
    ids = guard.guarded_metric_ids(cfg)
    assert set(ids) == {"lhb_count", "a_fund_margin", "a_fund_margin_szse", "a_fund_margin_bse"}
    assert "a_fund_margin" in ids          # 用户可见两融 KPI / 序列必须被守卫比对
    assert "a_amount" not in ids           # 非 lhb 组、非两融前缀 → 不纳入
    assert "disabled_margin" not in ids    # enabled=False 跳过
    assert guard.MARGIN_FUNC_PREFIX == "stock_margin"
    assert "stock_margin_sse".startswith(guard.MARGIN_FUNC_PREFIX)
    assert "stock_margin_szse".startswith(guard.MARGIN_FUNC_PREFIX)


# ───────────────────── ② 真实 DB → 载荷 端到端 ─────────────────────

def _build_sandbox_db(repo: Path) -> None:
    """用生产 SCHEMA 建库 + 造最小数据（情绪分 + KPI 指标行）。"""
    sys.path.insert(0, str(REPO_ROOT))
    from app.db import SCHEMA  # 只取建表语句, 不连生产库

    db = repo / "data" / "sentiment.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    try:
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT INTO score_daily (date, score_id, value, is_freeze, is_overheat, components) "
            "VALUES ('20261201', 'a_sentiment', 55.0, 0, 0, '{}')")
        conn.execute(
            "INSERT INTO score_daily (date, score_id, value, is_freeze, is_overheat, components) "
            "VALUES ('20261201', 'sentiment_hs300', 50.0, 0, 0, '{}')")
        for mid, val in (("lhb_count", 105.0), ("a_fund_margin", 18888.0)):
            conn.execute(
                "INSERT INTO daily_metric (date, metric_id, value, source) VALUES (?,?,?,?)",
                ("20261201", mid, val, "test"))
        conn.commit()
    finally:
        conn.close()


_GEN_SCRIPT = """
import json, os, sys
sys.path.insert(0, {tests!r})
from _ci_stubs import install_missing_third_party_stubs
install_missing_third_party_stubs()   # CI 未装 requests/akshare/... 时与 conftest 同款桩(子进程不加载 conftest)
sys.path.insert(0, {scripts!r})
from check_lhb_rzhb_deploy_needed import payloads_from_db
payloads = payloads_from_db()
out = sys.argv[1]
for name, obj in payloads.items():
    # 模拟 export.write_json：受管 JSON(仅 overview 在名单内)注入 FX 激活标记后落盘；
    # a-stock-*.json 不在受管名单, 保持原样
    if name == "overview.json" and isinstance(obj, dict):
        obj["_fx_activation"] = "inactive"
    with open(os.path.join(out, name), "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
"""

_HELPER_WRAPPER = """
import runpy, sys
sys.path.insert(0, {tests!r})
from _ci_stubs import install_missing_third_party_stubs
install_missing_third_party_stubs()   # 同上: CI stub, 防子进程 ModuleNotFoundError
sys.argv = [{helper!r}] + sys.argv[1:]
runpy.run_path({helper!r}, run_name="__main__")
"""


def _sandbox_env(repo: Path) -> dict:
    env = dict(os.environ)
    env["REPO"] = str(repo)
    env["GIT_REPO"] = str(repo)
    env["MAIN_REPO"] = str(repo)
    env.pop("LHB_DEPLOY_GUARD_DISABLE", None)
    env.pop("RZHB_DEPLOY_GUARD_DISABLE", None)
    return env


def _write_payloads_from_db(repo: Path) -> None:
    data_dir = repo / "static-site" / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [sys.executable, "-c",
         _GEN_SCRIPT.format(tests=str(SCRIPTS / "tests"), scripts=str(SCRIPTS)), str(data_dir)],
        env=_sandbox_env(repo), cwd=str(repo), check=True, timeout=180,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )


def _run_helper(repo: Path, chain: str = "lhb") -> subprocess.CompletedProcess:
    wrapper = _HELPER_WRAPPER.format(tests=str(SCRIPTS / "tests"), helper=str(HELPER))
    return subprocess.run(
        [sys.executable, "-c", wrapper, "--chain", chain,
         "--data-dir", str(repo / "static-site" / "data"),
         "--state-file", str(repo / "data" / "deploy_fail_state.json")],
        env=_sandbox_env(repo), cwd=str(repo), timeout=180,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )


def test_end_to_end_no_change_skips(tmp_path):
    _build_sandbox_db(tmp_path)
    _write_payloads_from_db(tmp_path)
    _touch_state(tmp_path / "data" / "deploy_fail_state.json", _now_str())

    r = _run_helper(tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "跳过重复 deploy" in r.stdout


def test_end_to_end_db_changed_needs_deploy(tmp_path):
    _build_sandbox_db(tmp_path)
    _write_payloads_from_db(tmp_path)
    _touch_state(tmp_path / "data" / "deploy_fail_state.json", _now_str())

    conn = sqlite3.connect(tmp_path / "data" / "sentiment.db")
    try:  # 兜底轮又采到更完整的数据 → 情绪分变化, 必须 deploy
        conn.execute("UPDATE score_daily SET value = value + 1.0 "
                     "WHERE score_id='a_sentiment' AND date='20261201'")
        conn.commit()
    finally:
        conn.close()

    r = _run_helper(tmp_path)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "需要 deploy" in r.stdout


def test_end_to_end_series_only_change_needs_deploy(tmp_path):
    """端到端 F1 回归: 只新增 lhb_inst_net 日值（overview 完全不变）→ 仍必须 deploy。

    lhb_inst_net 只随 a-stock-*.json 发布（前端龙虎榜「机构」曲线），不在 overview 里；
    修复前守卫只看 overview 会误跳过, 致 a-stock 各区间产物滞后。
    """
    _build_sandbox_db(tmp_path)
    _write_payloads_from_db(tmp_path)
    _touch_state(tmp_path / "data" / "deploy_fail_state.json", _now_str())

    conn = sqlite3.connect(tmp_path / "data" / "sentiment.db")
    try:  # 只动龙虎榜机构净买入序列（不在 KPI_METRIC_IDS ⇒ overview 不变）
        conn.execute("INSERT INTO daily_metric (date, metric_id, value, source) "
                     "VALUES ('20261202', 'lhb_inst_net', 9.5, 'test')")
        conn.commit()
    finally:
        conn.close()

    r = _run_helper(tmp_path)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "a-stock-all.json" in r.stdout and "lhb_inst_net" in r.stdout, r.stdout
    assert "[overview.json] ✓" in r.stdout, r.stdout   # overview 确实没变
    assert "需要 deploy" in r.stdout


def test_end_to_end_export_not_pushed_needs_deploy(tmp_path):
    """产物与 DB 一致, 但最近成功部署早于产物写入（push 失败场景）→ 仍要 deploy。"""
    _build_sandbox_db(tmp_path)
    _write_payloads_from_db(tmp_path)
    old = (datetime.now() - timedelta(days=1)).strftime(guard.SUCCESS_TS_FMT)
    _touch_state(tmp_path / "data" / "deploy_fail_state.json", old)

    r = _run_helper(tmp_path, chain="rzhb")
    assert r.returncode == 1, r.stdout + r.stderr
    assert "晚于最近一次成功 deploy" in r.stdout


_CI_SIM_SCRIPT = """
import importlib.util, json, os, sys
_real_find_spec = importlib.util.find_spec
def _fake_find_spec(name, *a, **k):
    # 模拟 CI 门禁 ⑧ 只装 pytest/pyyaml/numpy/pandas/pyarrow（缺 requests/akshare）
    if name.split(".")[0] in ("requests", "akshare"):
        return None
    return _real_find_spec(name, *a, **k)
importlib.util.find_spec = _fake_find_spec
for _m in ("requests", "akshare"):
    sys.modules.pop(_m, None)
sys.path.insert(0, {tests!r})
from _ci_stubs import install_missing_third_party_stubs
stubbed = install_missing_third_party_stubs()
assert "requests" in stubbed and "akshare" in stubbed, stubbed
sys.path.insert(0, {scripts!r})
from check_lhb_rzhb_deploy_needed import payloads_from_db
p = payloads_from_db()
assert "overview.json" in p and "today" in p["overview.json"]
assert "lhb_inst_net" in p["a-stock-all.json"]["metrics"]   # 受管序列也须能在 CI 缺库下算出
print("CI_SIM_OK")
"""


def test_payload_compute_with_ci_missing_libs(tmp_path):
    """CI 缺 requests/akshare 时, 子进程先装 _ci_stubs 桩仍能现算载荷（防本机绿 CI 红）。"""
    _build_sandbox_db(tmp_path)
    r = subprocess.run(
        [sys.executable, "-c",
         _CI_SIM_SCRIPT.format(tests=str(SCRIPTS / "tests"), scripts=str(SCRIPTS))],
        env=_sandbox_env(tmp_path), cwd=str(tmp_path), timeout=180,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    assert r.returncode == 0, (r.stdout or "") + (r.stderr or "")
    assert "CI_SIM_OK" in r.stdout


# ────────────── ③ lhb/rzhb 两个 shell 的接线（桩掉 python/deploy）──────────────

_PY_STUB = """#!/bin/bash
# 测试桩: 只识别 lhb/rzhb_backfill.sh 的几类调用, 不连真库/不发网络
case "$1" in
  -c)
    case "$2" in
      *is_trading_day*) echo 1 ;;
      *collect*) echo "[stub] collected"; echo "[stub] date=20261203 ok=2 fail=0" ;;
      *runner*) echo "[stub] compute ok" ;;
      *) echo "[stub] ok" ;;
    esac
    exit 0 ;;
  */with_lock.py)
    shift 3   # 跳过 <with_lock.py> --nb <lock>
    exec "$@" ;;
  */check_lhb_rzhb_deploy_needed.py)
    exit "${STUB_GUARD_RC:-1}" ;;
  */gen_schedule_stats.py)
    echo called > "$MARKER_DIR/gen_stats.called"; exit 0 ;;
  *)
    exit 0 ;;
esac
"""


def _build_shell_sandbox(repo: Path) -> None:
    (repo / ".venv" / "bin").mkdir(parents=True)
    py = repo / ".venv" / "bin" / "python"
    py.write_text(_PY_STUB, encoding="utf-8")
    py.chmod(0o755)
    (repo / "scripts").mkdir()
    (repo / "scripts" / "with_lock.py").write_text("# stub\n", encoding="utf-8")
    (repo / "scripts" / "check_lhb_rzhb_deploy_needed.py").write_text("# stub\n", encoding="utf-8")
    (repo / "scripts" / "gen_schedule_stats.py").write_text("# stub\n", encoding="utf-8")
    (repo / "scripts" / "deploy.sh").write_text(
        '#!/bin/bash\necho "$@" > "$MARKER_DIR/deploy.called"\nexit 0\n', encoding="utf-8")
    (repo / "scripts" / "push_schedule_stats.sh").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    (repo / "markers").mkdir()


def _run_backfill(script: Path, repo: Path, guard_rc: int,
                  extra_env: dict | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.update({"REPO": str(repo), "GIT_REPO": str(repo), "MAIN_REPO": str(repo),
                "STUB_GUARD_RC": str(guard_rc), "MARKER_DIR": str(repo / "markers")})
    env.pop("LHB_LOCKED", None)
    env.pop("RZHB_LOCKED", None)
    env.pop("LHB_DEPLOY_GUARD_DISABLE", None)
    env.pop("RZHB_DEPLOY_GUARD_DISABLE", None)
    if extra_env:
        env.update(extra_env)
    # stderr 独立收集: 与 stdout 合并会按字节交织, 可能把多字节字符切断(假解码错)
    r = subprocess.run(
        ["bash", str(script)], env=env, cwd=str(repo), timeout=120,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace",
    )
    r.stdout = (r.stdout or "") + (r.stderr or "")   # 断言/失败信息用合并视图
    return r


def test_lhb_shell_skips_deploy_when_guard_says_no_change(tmp_path):
    _build_shell_sandbox(tmp_path)
    r = _run_backfill(LHB_BACKFILL, tmp_path, guard_rc=0)
    assert r.returncode == 0, r.stdout
    assert not (tmp_path / "markers" / "deploy.called").exists(), "兜底轮无变化却调用了 deploy"
    assert "跳过重复 deploy" in r.stdout
    assert (tmp_path / "markers" / "gen_stats.called").exists(), "跳过 deploy 也应刷新任务统计"


def test_lhb_shell_deploys_when_guard_says_changed(tmp_path):
    _build_shell_sandbox(tmp_path)
    r = _run_backfill(LHB_BACKFILL, tmp_path, guard_rc=1)
    assert r.returncode == 0, r.stdout
    marker = tmp_path / "markers" / "deploy.called"
    assert marker.exists(), "有变化却未调用 deploy"
    assert "lhb" in marker.read_text(encoding="utf-8")


def test_lhb_shell_guard_disable_forces_deploy(tmp_path):
    _build_shell_sandbox(tmp_path)
    r = _run_backfill(LHB_BACKFILL, tmp_path, guard_rc=0,
                      extra_env={"LHB_DEPLOY_GUARD_DISABLE": "1"})
    assert r.returncode == 0, r.stdout
    assert (tmp_path / "markers" / "deploy.called").exists(), "逃生开关应强制 deploy"


def test_rzhb_shell_skips_deploy_when_guard_says_no_change(tmp_path):
    _build_shell_sandbox(tmp_path)
    r = _run_backfill(RZHB_BACKFILL, tmp_path, guard_rc=0)
    assert r.returncode == 0, r.stdout
    assert not (tmp_path / "markers" / "deploy.called").exists(), "重跑轮无变化却调用了 deploy"
    assert "跳过重复 deploy" in r.stdout
    assert (tmp_path / "markers" / "gen_stats.called").exists(), "跳过 deploy 也应刷新任务统计"


def test_rzhb_shell_deploys_when_guard_says_changed(tmp_path):
    _build_shell_sandbox(tmp_path)
    r = _run_backfill(RZHB_BACKFILL, tmp_path, guard_rc=1)
    assert r.returncode == 0, r.stdout
    marker = tmp_path / "markers" / "deploy.called"
    assert marker.exists(), "有变化却未调用 deploy"
    assert "rzhb" in marker.read_text(encoding="utf-8")


def test_rzhb_shell_guard_disable_forces_deploy(tmp_path):
    _build_shell_sandbox(tmp_path)
    r = _run_backfill(RZHB_BACKFILL, tmp_path, guard_rc=0,
                      extra_env={"RZHB_DEPLOY_GUARD_DISABLE": "1"})
    assert r.returncode == 0, r.stdout
    assert (tmp_path / "markers" / "deploy.called").exists(), "逃生开关应强制 deploy"