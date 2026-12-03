#!/usr/bin/env python3
"""test_futures_fallback_skip_deploy_20261203.py — 期货兜底轮「无变化不重复 deploy」自测。

覆盖（对应 docs/ops/futures-fallback-skip-deploy-20261203.md）:
  ① 纯判定函数 decide(): 内容一致且已成功部署 → 跳过; 内容变化 / 产物缺失 /
     状态缺失 / 产物晚于成功时间 → 需要 deploy。
  ② 真实 DB → 载荷 的端到端: 临时沙箱建库 + 现算产物写盘, 跑
     check_futures_deploy_needed.py 子进程, 断言「无变化 → exit 0」「加一行 → exit 1」
     「产物晚于 last_success_at（模拟 export 写完但 push 失败）→ exit 1」。
  ③ futures_backfill.sh 接线: 沙箱桩掉 python/deploy.sh, 断言兜底轮判定 exit 0 时
     **不调用 deploy.sh**、判定 exit 1 时**调用 deploy.sh**（有变化按规则处理）。

隔离: 全部临时目录（临时 DB / 临时 static-site/data / 临时 state 文件）, 不碰生产库,
不跑 export/deploy 真链路, 零外发。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent
REPO_ROOT = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))

import check_futures_deploy_needed as guard  # noqa: E402

HELPER = SCRIPTS / "check_futures_deploy_needed.py"
BACKFILL = SCRIPTS / "futures_backfill.sh"


# ─────────────────────────── ① 纯判定函数 ───────────────────────────

def _write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def _touch_state(path: Path, last_success_at: str) -> None:
    _write_json(path, {"consecutive_fail": 0, "last_success_at": last_success_at})


def _make_artifacts(data_dir: Path, payloads: dict) -> None:
    for name in guard.ARTIFACTS:
        _write_json(data_dir / name, payloads[name])


def _payloads(sentinel: str = "a") -> dict:
    return {
        "futures.json": {"summary": {"date": "20261203", "tag": sentinel}},
        "futures_acc_trend.json": {"dates": ["20261203"], "series": {"中信期货": [1]}},
        "futures_acc_conclusion.json": {"as_of_date": "20261203", "streak": sentinel},
    }


def test_decide_skip_when_identical_and_deployed(tmp_path):
    data_dir = tmp_path / "static-site" / "data"
    _make_artifacts(data_dir, _payloads())
    state = tmp_path / "data" / "deploy_fail_state.json"
    _touch_state(state, datetime.now().strftime(guard.SUCCESS_TS_FMT))

    need, lines = guard.decide(_payloads(), data_dir, state)
    assert need is False, lines
    assert any("deploy-state" in x and "✓" in x for x in lines)


def test_decide_deploy_when_content_changed(tmp_path):
    data_dir = tmp_path / "static-site" / "data"
    _make_artifacts(data_dir, _payloads("old"))
    state = tmp_path / "data" / "deploy_fail_state.json"
    _touch_state(state, datetime.now().strftime(guard.SUCCESS_TS_FMT))

    need, lines = guard.decide(_payloads("new"), data_dir, state)
    assert need is True
    assert any("futures.json" in x and "✗" in x for x in lines)


def test_decide_deploy_when_artifact_missing(tmp_path):
    data_dir = tmp_path / "static-site" / "data"
    _make_artifacts(data_dir, _payloads())
    (data_dir / "futures_acc_conclusion.json").unlink()
    state = tmp_path / "data" / "deploy_fail_state.json"
    _touch_state(state, datetime.now().strftime(guard.SUCCESS_TS_FMT))

    need, lines = guard.decide(_payloads(), data_dir, state)
    assert need is True
    assert any("产物不存在" in x for x in lines)


def test_decide_deploy_when_state_missing(tmp_path):
    data_dir = tmp_path / "static-site" / "data"
    _make_artifacts(data_dir, _payloads())
    need, lines = guard.decide(_payloads(), data_dir, tmp_path / "data" / "nope.json")
    assert need is True
    assert any("部署状态文件不存在" in x for x in lines)


def test_decide_deploy_when_artifact_newer_than_last_success(tmp_path):
    """模拟 export 写完但 git push 失败: 产物 mtime 晚于最近成功时间 → 必须重跑 deploy。"""
    data_dir = tmp_path / "static-site" / "data"
    _make_artifacts(data_dir, _payloads())
    old = (datetime.now() - timedelta(days=2)).strftime(guard.SUCCESS_TS_FMT)
    state = tmp_path / "data" / "deploy_fail_state.json"
    _touch_state(state, old)

    need, lines = guard.decide(_payloads(), data_dir, state)
    assert need is True
    assert any("晚于最近一次成功 deploy" in x for x in lines)


def test_decide_deploy_when_state_corrupt(tmp_path):
    data_dir = tmp_path / "static-site" / "data"
    _make_artifacts(data_dir, _payloads())
    state = tmp_path / "data" / "deploy_fail_state.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text("{not json", encoding="utf-8")

    need, _ = guard.decide(_payloads(), data_dir, state)
    assert need is True


# ───────────────────── ② 真实 DB → 载荷 端到端 ─────────────────────

def _build_sandbox_db(repo: Path) -> None:
    """用生产 SCHEMA 建库 + 造最小期货数据（3 角色 × 4 品种 + 指数收盘）。"""
    sys.path.insert(0, str(REPO_ROOT))
    from app.db import SCHEMA  # 只取建表语句, 不连生产库

    db = repo / "data" / "sentiment.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    try:
        conn.executescript(SCHEMA)
        roles = ("中信期货", "top20", "国泰君安")
        days = ["20261201", "20261202", "20261203"]
        for i, day in enumerate(days):
            for role in roles:
                for j, variety in enumerate(("IF", "IC", "IH", "IM")):
                    net = float(100 + i * 10 + j)
                    conn.execute(
                        "INSERT INTO futures_position (date, variety, role, total_long, "
                        "total_short, net_position, net_ratio, long_chg, short_chg, "
                        "contract_count, source) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (day, variety, role, net + 50, 50.0, net, net / (net + 100),
                         float(j + 1), float(i), 1000, "test"),
                    )
            conn.execute(
                "INSERT INTO index_daily (date, index_id, open, high, low, close, pct_change) "
                "VALUES (?, 'sh', 3000, 3050, 2990, ?, 0.5)",
                (day, float(3000 + i * 20)),
            )
        conn.commit()
    finally:
        conn.close()


_GEN_SCRIPT = """
import json, os, sys
sys.path.insert(0, {tests!r})
from _ci_stubs import install_missing_third_party_stubs
install_missing_third_party_stubs()   # CI 未装 requests/akshare/... 时与 conftest 同款桩(子进程不加载 conftest)
sys.path.insert(0, {scripts!r})
from check_futures_deploy_needed import payloads_from_db
payloads = payloads_from_db()
out = sys.argv[1]
for name, obj in payloads.items():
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
    env.pop("FUTURES_DEPLOY_GUARD_DISABLE", None)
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


def _run_helper(repo: Path) -> subprocess.CompletedProcess:
    wrapper = _HELPER_WRAPPER.format(tests=str(SCRIPTS / "tests"), helper=str(HELPER))
    return subprocess.run(
        [sys.executable, "-c", wrapper,
         "--data-dir", str(repo / "static-site" / "data"),
         "--state-file", str(repo / "data" / "deploy_fail_state.json")],
        env=_sandbox_env(repo), cwd=str(repo), timeout=180,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )


def test_end_to_end_no_change_skips(tmp_path):
    _build_sandbox_db(tmp_path)
    _write_payloads_from_db(tmp_path)
    _touch_state(tmp_path / "data" / "deploy_fail_state.json",
                 datetime.now().strftime(guard.SUCCESS_TS_FMT))

    r = _run_helper(tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "跳过重复 deploy" in r.stdout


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
from check_futures_deploy_needed import payloads_from_db
p = payloads_from_db()
assert "futures.json" in p and p["futures.json"].get("summary")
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


def test_end_to_end_db_changed_needs_deploy(tmp_path):
    _build_sandbox_db(tmp_path)
    _write_payloads_from_db(tmp_path)
    _touch_state(tmp_path / "data" / "deploy_fail_state.json",
                 datetime.now().strftime(guard.SUCCESS_TS_FMT))

    conn = sqlite3.connect(tmp_path / "data" / "sentiment.db")
    try:  # 兜底轮多补到一个品种 → 内容变化, 必须 deploy
        conn.execute(
            "UPDATE futures_position SET net_position = net_position + 7.0 "
            "WHERE date='20261203' AND role='中信期货' AND variety='IM'")
        conn.commit()
    finally:
        conn.close()

    r = _run_helper(tmp_path)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "需要 deploy" in r.stdout


def test_end_to_end_export_not_pushed_needs_deploy(tmp_path):
    """产物与 DB 一致, 但最近成功部署早于产物写入（push 失败场景）→ 仍要 deploy。"""
    _build_sandbox_db(tmp_path)
    _write_payloads_from_db(tmp_path)
    old = (datetime.now() - timedelta(days=1)).strftime(guard.SUCCESS_TS_FMT)
    _touch_state(tmp_path / "data" / "deploy_fail_state.json", old)

    r = _run_helper(tmp_path)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "晚于最近一次成功 deploy" in r.stdout


# ─────────────── ③ futures_backfill.sh 接线（桩掉 python/deploy）───────────────

_PY_STUB = """#!/bin/bash
# 测试桩: 只识别 futures_backfill.sh 的几类调用, 不连真库/不发网络
case "$1" in
  -c)
    case "$2" in
      *is_trading_day*) echo 1 ;;
      *collect_daily*) echo "[futures] 20261203: collected 46 variety-role combos (IF, IC, IH, IM)"; echo "[futures] accuracy: 120 rows" ;;
    esac
    exit 0 ;;
  */with_lock.py)
    shift 3   # 跳过 <with_lock.py> --nb <lock>
    exec "$@" ;;
  */check_futures_deploy_needed.py)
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
    (repo / "scripts" / "check_futures_deploy_needed.py").write_text("# stub\n", encoding="utf-8")
    (repo / "scripts" / "gen_schedule_stats.py").write_text("# stub\n", encoding="utf-8")
    (repo / "scripts" / "deploy.sh").write_text(
        '#!/bin/bash\necho "$@" > "$MARKER_DIR/deploy.called"\nexit 0\n', encoding="utf-8")
    (repo / "scripts" / "push_schedule_stats.sh").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    (repo / "markers").mkdir()


def _run_backfill(repo: Path, guard_rc: int) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.update({"REPO": str(repo), "GIT_REPO": str(repo), "MAIN_REPO": str(repo),
                "STUB_GUARD_RC": str(guard_rc), "MARKER_DIR": str(repo / "markers")})
    env.pop("FUTURES_LOCKED", None)
    env.pop("FUTURES_DEPLOY_GUARD_DISABLE", None)
    # stderr 独立收集: 与 stdout 合并会按字节交织, 可能把多字节字符切断(假解码错)
    r = subprocess.run(
        ["bash", str(BACKFILL)], env=env, cwd=str(repo), timeout=120,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace",
    )
    r.stdout = (r.stdout or "") + (r.stderr or "")   # 断言/失败信息用合并视图
    return r


def test_shell_skips_deploy_when_guard_says_no_change(tmp_path):
    _build_shell_sandbox(tmp_path)
    r = _run_backfill(tmp_path, guard_rc=0)
    assert r.returncode == 0, r.stdout
    assert not (tmp_path / "markers" / "deploy.called").exists(), "兜底轮无变化却调用了 deploy"
    assert "跳过重复 deploy" in r.stdout
    assert (tmp_path / "markers" / "gen_stats.called").exists(), "跳过 deploy 也应刷新任务统计"


def test_shell_deploys_when_guard_says_changed(tmp_path):
    _build_shell_sandbox(tmp_path)
    r = _run_backfill(tmp_path, guard_rc=1)
    assert r.returncode == 0, r.stdout
    marker = tmp_path / "markers" / "deploy.called"
    assert marker.exists(), "有变化却未调用 deploy"
    assert "futures" in marker.read_text(encoding="utf-8")


def test_shell_guard_disable_forces_deploy(tmp_path):
    _build_shell_sandbox(tmp_path)
    env = dict(os.environ)
    env.update({"REPO": str(tmp_path), "GIT_REPO": str(tmp_path), "MAIN_REPO": str(tmp_path),
                "STUB_GUARD_RC": "0", "MARKER_DIR": str(tmp_path / "markers"),
                "FUTURES_DEPLOY_GUARD_DISABLE": "1"})
    env.pop("FUTURES_LOCKED", None)
    r = subprocess.run(["bash", str(BACKFILL)], env=env, cwd=str(tmp_path), timeout=120,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                       errors="replace")
    assert r.returncode == 0, (r.stdout or "") + (r.stderr or "")
    assert (tmp_path / "markers" / "deploy.called").exists(), "逃生开关应强制 deploy"