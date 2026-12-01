"""fund-nav 异步上传「数据已恢复但告警不闭环」修复证据用例(2026-12-01)。

病灶(实测依据): 云上 2026-11-30 21:31:29 日志 :6906 上传完成 239/250、:6908 FAILED_FILES
11 个桶、:6911 rc=1;随后 :6933 recover-protected rc=0、:6943 256 个桶回写 state、
:6944 恢复后 confirmed 261 —— 最终确认全覆盖,但主链仍 rc=1 走失败分支 ⇒ 失败告警照发、
不发 [恢复]、台账不闭合。

本文件覆盖实现预期(§5.7):
  ① 部分失败但 recover 后全覆盖 ⇒ 主链 rc=0 + 恢复通知被调用一次 + 失败告警不发;
  ② recover 后仍有未确认(或无确认证据) ⇒ rc 保持非零 + 失败告警照发 + 不发恢复;
  ③ 全成功 ⇒ rc=0 且恢复通知只调用一次(不重复)。

纪律: 全程 stub/dry-run, 禁真实上传/真实 R2/真实外发(FUND_NAV_NOTIFY_DRY_RUN=1, L48);
不写死日期(episode 时间戳用运行时刻, L51);单元判定直接调模块函数。
"""
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
SELFHEAL_SRC = SCRIPTS / "nav_journal_selfheal.py"


def _load_selfheal():
    spec = importlib.util.spec_from_file_location("nav_journal_selfheal_ack", SELFHEAL_SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── 单元: ack_failed_nav 判定口径 ───────────────────────────────────────

def _write_bucket(repo: Path, name: str, body: bytes) -> str:
    d = repo / "static-site" / "data" / "nav_bucket"
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_bytes(body)
    return hashlib.md5(body).hexdigest()


def _write_state(repo: Path, entries: dict) -> None:
    """按**生产布局**写状态账目(P0 2026-12-01 审查修正)。

    唯一写方 upload_r2._sync_nav_state_from_recovered 写的是
    STATIC_DIR.parent/"data"/".r2_fund_nav_state.json" = $REPO/data/...(STATIC_DIR=REPO/static-site)。
    原先测试与实现都错用 static-site/data/ ⇒ 互相假绿; 此处钉死生产路径。
    """
    p = repo / "data" / ".r2_fund_nav_state.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"files": entries, "count": len(entries)}), encoding="utf-8")


def _row(key: str, state: str) -> dict:
    return {"key": key, "state": state}


def test_ack_recovered_when_all_failed_buckets_confirmed(tmp_path):
    mod = _load_selfheal()
    m12 = _write_bucket(tmp_path, "12.json", b'{"a":1}')
    m3 = _write_bucket(tmp_path, "3.json", b'{"b":2}')
    _write_state(tmp_path, {"12.json": {"size": 7, "md5": m12},
                            "3.json": {"size": 7, "md5": m3}})
    rows = [_row("nav_bucket/12.json", "confirmed"), _row("nav_bucket/3.json", "confirmed"),
            _row("data/nextday_plan.json", "preparing")]  # 非 NAV 未决键不拖累本轮
    ok, unresolved = mod.ack_failed_nav(tmp_path, rows, "12.json, 3.json")
    assert ok, unresolved
    assert unresolved == []


def test_ack_not_recovered_when_still_unknown(tmp_path):
    mod = _load_selfheal()
    m12 = _write_bucket(tmp_path, "12.json", b"x")
    _write_state(tmp_path, {"12.json": {"size": 1, "md5": m12}})
    rows = [_row("nav_bucket/12.json", "unknown")]
    ok, unresolved = mod.ack_failed_nav(tmp_path, rows, "12.json")
    assert not ok
    assert any("journal=unknown" in u for u in unresolved)


def test_ack_not_recovered_when_journal_row_missing(tmp_path):
    mod = _load_selfheal()
    m12 = _write_bucket(tmp_path, "12.json", b"x")
    _write_state(tmp_path, {"12.json": {"size": 1, "md5": m12}})
    ok, unresolved = mod.ack_failed_nav(tmp_path, [], "12.json")
    assert not ok
    assert any("journal=None" in u for u in unresolved)


def test_ack_not_recovered_when_state_md5_differs(tmp_path):
    mod = _load_selfheal()
    _write_bucket(tmp_path, "12.json", b"new-bytes")
    _write_state(tmp_path, {"12.json": {"size": 1, "md5": "deadbeef"}})
    rows = [_row("nav_bucket/12.json", "confirmed")]
    ok, unresolved = mod.ack_failed_nav(tmp_path, rows, "12.json")
    assert not ok
    assert any("state-md5-mismatch" in u for u in unresolved)


def test_ack_not_recovered_when_local_file_missing(tmp_path):
    mod = _load_selfheal()
    _write_state(tmp_path, {"12.json": {"size": 1, "md5": "a" * 32}})
    rows = [_row("nav_bucket/12.json", "confirmed")]
    ok, unresolved = mod.ack_failed_nav(tmp_path, rows, "12.json")
    assert not ok
    assert any("local-missing" in u for u in unresolved)


def test_ack_rejects_empty_failed_files(tmp_path):
    mod = _load_selfheal()
    ok, unresolved = mod.ack_failed_nav(tmp_path, [], "")
    assert not ok and unresolved == ["<no FAILED_FILES>"]


def test_ack_accepts_legacy_string_state_value(tmp_path):
    mod = _load_selfheal()
    m12 = _write_bucket(tmp_path, "12.json", b"x")
    _write_state(tmp_path, {"12.json": m12})  # 旧单字段 {name: md5}
    rows = [_row("nav_bucket/12.json", "confirmed")]
    ok, unresolved = mod.ack_failed_nav(tmp_path, rows, "12.json")
    assert ok, unresolved


def test_ack_true_under_production_layout(tmp_path):
    """P0(2026-12-01 审查): 生产布局下(state 在 $REPO/data/...)ack 必须为 True。

    与 test_ack_recovered_* 一起防「测试与实现共用同一个错路径互相假绿」:
    本用例显式断言读的就是 $REPO/data/.r2_fund_nav_state.json。
    """
    mod = _load_selfheal()
    m12 = _write_bucket(tmp_path, "12.json", b'{"p":1}')
    _write_state(tmp_path, {"12.json": {"size": 7, "md5": m12}})
    assert (tmp_path / "data" / ".r2_fund_nav_state.json").exists()
    rows = [_row("nav_bucket/12.json", "confirmed")]
    ok, unresolved = mod.ack_failed_nav(tmp_path, rows, "12.json")
    assert ok, unresolved


def test_ack_false_when_state_only_in_wrong_site_path(tmp_path):
    """反向守卫: state 只放在旧错路径 static-site/data/ 时**不得**判恢复。"""
    mod = _load_selfheal()
    m12 = _write_bucket(tmp_path, "12.json", b'{"q":1}')
    wrong = tmp_path / "static-site" / "data" / ".r2_fund_nav_state.json"
    wrong.parent.mkdir(parents=True, exist_ok=True)
    wrong.write_text(json.dumps({"files": {"12.json": {"size": 7, "md5": m12}},
                                 "count": 1}), encoding="utf-8")
    rows = [_row("nav_bucket/12.json", "confirmed")]
    ok, unresolved = mod.ack_failed_nav(tmp_path, rows, "12.json")
    assert not ok
    assert any("state-unreadable" in u for u in unresolved)


# ── 端到端: 真 shell 编排(假上传命令 + dry-run 通知) ─────────────────────

def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".venv" / "bin").mkdir(parents=True)
    os.symlink(sys.executable, repo / ".venv" / "bin" / "python")
    os.symlink(SCRIPTS, repo / "scripts")
    (repo / "data" / "logs").mkdir(parents=True)
    (repo / "data" / "alerts").mkdir(parents=True)
    (repo / "static-site" / "data" / "nav_bucket").mkdir(parents=True)
    return repo


def _write_fake_upload(repo: Path, fail_times: int) -> Path:
    f = repo / "fake_upload.sh"
    f.write_text(
        "#!/usr/bin/env bash\n"
        "n=$(cat \"$COUNT_FILE\" 2>/dev/null || echo 0); n=$((n+1)); echo \"$n\" > \"$COUNT_FILE\"\n"
        "echo \"[fake-upload] attempt $n\"\n"
        f"if [ \"$n\" -le {fail_times} ]; then echo \"FAILED_FILES: 12.json, 3.json\"; exit 1; fi\n"
        "exit 0\n",
        encoding="utf-8")
    f.chmod(0o755)
    return f


def _open_episode(repo: Path) -> None:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    (repo / "data" / "alerts" / "critical_episode_state.json").write_text(json.dumps({
        "fund_nav_async_upload_fail": {
            "status": "open", "subject": "[告警] fund-nav R2 异步上传失败",
            "first_opened": now, "last_opened": now, "open_count": 1,
            "last_recovered": None}}), encoding="utf-8")


def _journal_confirmed(repo: Path, names) -> None:
    root = repo / "data" / ".r2-protected"
    root.mkdir(parents=True, exist_ok=True)
    for i, name in enumerate(names):
        key = f"nav_bucket/{name}"
        (root / f"row{i}.json").write_text(json.dumps(
            {"key": key, "state": "confirmed", "confirmed": True}), encoding="utf-8")


def _run(repo: Path, retry: str = "0", retry_delay: str = None) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "REPO": str(repo), "GIT_REPO": str(repo),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "FUND_NAV_UPLOAD_CMD": f"bash {repo / 'fake_upload.sh'}",
        "FUND_NAV_UPLOAD_RETRY": retry,        # 默认单次尝试, 避免 90s 等待
        "FUND_NAV_NOTIFY_DRY_RUN": "1",        # §18 L48: 零外发
        "FUND_NAV_UPLOAD_LOCK": str(repo / "upload.lock"),
        "WITH_LOCK_NOTIFY_DRY_RUN": "1",
        "COUNT_FILE": str(repo / "attempts.txt"),
        # conftest 默认 ALERT_EPISODE_DISABLE=1(测试零副作用); 本组要验恢复通知接线,
        # 子进程里显式打开 episode 读写(dry-run 下不发送、不写状态, 仍零外发 L48)。
        "ALERT_EPISODE_DISABLE": "0",
    }
    if retry_delay is not None:
        env["FUND_NAV_RETRY_DELAY"] = retry_delay
    return subprocess.run(["bash", str(SCRIPTS / "fund_nav_upload_async.sh")],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=120, env=env, cwd=str(repo))


def _log(repo: Path) -> str:
    logs = sorted((repo / "data" / "logs").glob("fund_nav_upload_async_*.log"))
    assert logs, "应产生运行日志"
    return logs[-1].read_text(encoding="utf-8", errors="replace")


def test_e2e_recovered_flips_rc_and_notifies_recovery(tmp_path):
    """证据用例①: 部分失败但 recover 后全覆盖 ⇒ rc=0 + 恢复通知恰一次 + 失败告警不发。"""
    repo = _make_repo(tmp_path)
    _write_fake_upload(repo, fail_times=1)
    m12 = _write_bucket(repo, "12.json", b'{"c":1}')
    m3 = _write_bucket(repo, "3.json", b'{"d":2}')
    _write_state(repo, {"12.json": {"size": 7, "md5": m12},
                        "3.json": {"size": 7, "md5": m3}})
    _journal_confirmed(repo, ["12.json", "3.json"])   # 模拟 recover 后 journal 已 confirmed
    _open_episode(repo)

    r = _run(repo)
    log = _log(repo)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "主链 rc 1→0" in log
    assert "fund-nav R2 异步上传失败" not in log, "恢复闭环后不得再发失败告警"
    assert log.count("[notify][episode][dry-run] 将补恢复") == 1, "恢复通知应恰调用一次"
    assert not (repo / "data" / "alerts" / "fund_nav_upload_failed.json").exists()


def test_e2e_still_unresolved_keeps_rc_and_alarm(tmp_path):
    """证据用例②: recover 后仍有未确认(无确认证据) ⇒ rc 非零 + 失败告警 + 不发恢复。"""
    repo = _make_repo(tmp_path)
    _write_fake_upload(repo, fail_times=1)
    _write_bucket(repo, "12.json", b"x")
    _write_bucket(repo, "3.json", b"y")
    _open_episode(repo)
    # 不写 journal / state: 没有「已确认」证据 ⇒ 不得清绿

    r = _run(repo)
    log = _log(repo)
    assert r.returncode != 0, r.stdout + r.stderr
    assert "仍有未确认失败桶" in log
    assert "fund-nav R2 异步上传失败" in log
    assert "[notify][episode][dry-run] 将补恢复" not in log
    assert (repo / "data" / "alerts" / "fund_nav_upload_failed.json").exists()


def test_e2e_full_success_notifies_recovery_once(tmp_path):
    """证据用例③: 全成功 ⇒ rc=0 且恢复通知只发一次(不重复)。"""
    repo = _make_repo(tmp_path)
    _write_fake_upload(repo, fail_times=0)
    _open_episode(repo)

    r = _run(repo)
    log = _log(repo)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "fund-nav R2 异步上传失败" not in log
    assert log.count("[notify][episode][dry-run] 将补恢复") == 1


# ── P2-1(2026-12-01 审查): 轮次边界, 不得用首轮清单掩盖重试轮失败 ───────────

def _write_fake_upload_retry_blind(repo: Path) -> Path:
    """首轮给 FAILED_FILES 并失败; 重试轮失败但**无** FAILED_FILES 行(锁/路径类形态)。"""
    f = repo / "fake_upload.sh"
    f.write_text(
        "#!/usr/bin/env bash\n"
        "n=$(cat \"$COUNT_FILE\" 2>/dev/null || echo 0); n=$((n+1)); echo \"$n\" > \"$COUNT_FILE\"\n"
        "echo \"[fake-upload] attempt $n\"\n"
        "if [ \"$n\" -eq 1 ]; then echo \"FAILED_FILES: 12.json, 3.json\"; exit 1; fi\n"
        "echo '重试轮锁/路径类失败(本轮日志无 FAILED_FILES 行)'\n"
        "exit 2\n",
        encoding="utf-8")
    f.chmod(0o755)
    return f


def test_e2e_retry_round_without_failed_line_does_not_flip_rc(tmp_path):
    """P2-1: 首轮桶已 confirmed、重试轮无 FAILED_FILES ⇒ rc 保持非零, 不得被首轮清单翻 0。"""
    repo = _make_repo(tmp_path)
    _write_fake_upload_retry_blind(repo)
    m12 = _write_bucket(repo, "12.json", b'{"r":1}')
    m3 = _write_bucket(repo, "3.json", b'{"s":2}')
    _write_state(repo, {"12.json": {"size": 7, "md5": m12},
                        "3.json": {"size": 7, "md5": m3}})
    _journal_confirmed(repo, ["12.json", "3.json"])   # 旧逻辑会把首轮清单交给 ack → 误翻 0
    _open_episode(repo)

    r = _run(repo, retry="1", retry_delay="0")
    log = _log(repo)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "无自愈 ACK 判定依据" in log
    assert "主链 rc 1→0" not in log
    assert "fund-nav R2 异步上传失败" in log


# ── P2-2: 自愈步内层工作预算有界(外层 systemd TimeoutStartSec 另案) ────────

def _replace_py_with_recorder(repo: Path) -> None:
    py = repo / ".venv" / "bin" / "python"
    py.unlink()
    py.write_text(
        "#!/usr/bin/env bash\n"
        "printf '%s\\t%s\\n' \"$(basename \"${1:-}\")\" \"${R2_UPLOAD_WORK_TIMEOUT:-}\" >> \"$BUDGET_LOG\"\n"
        "exit 0\n", encoding="utf-8")
    py.chmod(0o755)


def _run_recorder(repo: Path, budget_log: Path, extra_env: dict = None) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "REPO": str(repo), "GIT_REPO": str(repo),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "FUND_NAV_UPLOAD_LOCKED": "1",          # 跳过 with_lock(它也会走 $PY)
        "FUND_NAV_UPLOAD_CMD": "true",          # 上传恒成功, 只观察自愈步预算
        "BUDGET_LOG": str(budget_log),
    }
    env.update(extra_env or {})
    return subprocess.run(["bash", str(SCRIPTS / "fund_nav_upload_async.sh")],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=60, env=env, cwd=str(repo))


def _budget_of(budget_log: Path, script_name: str):
    vals = [line.split("\t")[1] for line in budget_log.read_text().splitlines()
            if line.split("\t")[0] == script_name]
    return vals


def test_selfheal_work_budget_bounded_by_default(tmp_path):
    """P2-2(复审): 默认 900s —— 11-30 实测失败桶确认 460s、recover 全量 ≈540s, 600 贴顶且
    降级态更慢, 900 留余量; 120 只够 2-3 桶, 会让目标场景原样回归。"""
    repo = _make_repo(tmp_path)
    _replace_py_with_recorder(repo)
    budget_log = repo / "budget.tsv"
    r = _run_recorder(repo, budget_log)
    assert r.returncode == 0, r.stdout + r.stderr
    vals = _budget_of(budget_log, "nav_journal_selfheal.py")
    assert vals, budget_log.read_text()
    assert vals[0] == "900"


def test_selfheal_work_budget_invalid_falls_back_to_default(tmp_path):
    """非法值(非数字)回退默认 900, 不得把 0/空预算传下去。"""
    repo = _make_repo(tmp_path)
    _replace_py_with_recorder(repo)
    budget_log = repo / "budget.tsv"
    r = _run_recorder(repo, budget_log, {"FUND_NAV_SELFHEAL_BUDGET": "abc"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert _budget_of(budget_log, "nav_journal_selfheal.py") == ["900"]


def test_selfheal_work_budget_env_override(tmp_path):
    """预算可用 FUND_NAV_SELFHEAL_BUDGET 显式覆盖(排障/大积压时放宽)。"""
    repo = _make_repo(tmp_path)
    _replace_py_with_recorder(repo)
    budget_log = repo / "budget.tsv"
    r = _run_recorder(repo, budget_log, {"FUND_NAV_SELFHEAL_BUDGET": "45"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert _budget_of(budget_log, "nav_journal_selfheal.py") == ["45"]
