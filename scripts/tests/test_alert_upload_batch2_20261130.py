# -*- coding: utf-8 -*-
"""2026-11-30 批次2 · 组4(fund-nav 重试 + stale 事件超时 + 告警量治理)自验。

任务书: /tmp/task-batch2-20261130.md 组4;依据体检报告 a.md P1-2 / b.md P1-1、P2-3。

覆盖:
  [A] fund-nav 异步上传「并轮重试一次 + 失败桶清单落盘 + 成功清除」
      A1 首轮失败/重试成功 ⇒ 恰 2 次尝试、不外发告警、失败清单被清除、rc=0
      A2 两轮都失败 ⇒ 2 次尝试、告警(§18 L48: notify --dry-run 零外发)、
         失败清单保留且 files=最后一轮 FAILED_FILES
      A3 FUND_NAV_UPLOAD_RETRY=0 ⇒ 只尝试 1 次、告警、清单保留
  [B] upload_r2 失败桶优先补传
      B1 _prioritize_changed 纯函数: 清单内桶排最前、其余保持字典序、空清单原样
      B2 cmd_upload_fund_nav: 读失败清单 → priority_rels 传入引擎 → 成功后删除清单
      B3 清单损坏/越界内容(files 非 list / 带路径) 一律安全降级为 []
  [C] alert_stale_sweep 状态判定
      C1 producer 超期 active → stale_closed(留痕字段全); 未超期/已恢复/普通键/非法时间不动
      C2 conclusion_status: 功能未启用 → 关闭; 已启用 → 不动
      C3 run(): 关闭写回 + 审计落盘 + 其它键原样; --dry-run 不写状态/不写审计
      C4 摘要留痕命令走 --defer-digest(不即时外发; monkeypatch subprocess 断言命令)
      C5 ALERT_STALE_SWEEP_DISABLE=1 ⇒ main() 直接 noop(不读不写)
  [D] failed-units 同集合重复 critical → 摘要(repeat-set-digest)
      D1 alerted_sigs 7 天窗口内 + added ⇒ repeat-set-digest; 窗口外 ⇒ added
      D2 changed(迁移期)同口径; 24h 抖动抑制优先(静默)
      D3 _prune_alerted_sigs: 只留 7 天内、直发轮追加、同签名同秒去重、上限 20
  [E] 接线 shape 守卫: schedule_monitor 在 save_alert_state 之后调用 alert_stale_sweep

零外发(§18 L48): 本文件所有 notify 调用均 --dry-run / --defer-digest monkeypatch /
shell 侧 FUND_NAV_NOTIFY_DRY_RUN=1; 全部落盘面指向 tmp_path。时钟全部显式注入(L51)。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).absolute().parent.parent.parent   # scripts/tests -> 仓库根
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(Path(__file__).absolute().parent))

import alert_denoise_rules as adr  # noqa: E402
import check_failed_units as cfu  # noqa: E402
import upload_r2  # noqa: E402
import alert_stale_sweep as ass  # noqa: E402
import notify  # noqa: E402

_N = [0]


def _chk(cond, msg=""):
    _N[0] += 1
    assert cond, msg


@pytest.fixture(autouse=True)
def _restore_notify_repo():
    """run() 会改 notify.REPO(共享状态根) —— 每个用例后还原, 防泄漏到其它测试。"""
    old = notify.REPO
    yield
    notify.REPO = old


# ── 工具 ──────────────────────────────────────────────────────────────

def _make_repo(tmp_path: Path) -> Path:
    """最小 REPO 树: .venv/bin/python + scripts symlink + data 目录。"""
    repo = tmp_path / "repo"
    (repo / ".venv" / "bin").mkdir(parents=True)
    os.symlink(sys.executable, repo / ".venv" / "bin" / "python")
    os.symlink(SCRIPTS, repo / "scripts")
    (repo / "data" / "logs").mkdir(parents=True)
    (repo / "data" / "alerts").mkdir(parents=True)
    (repo / "static-site" / "data" / "nav_bucket").mkdir(parents=True)
    return repo


def _write_state(repo: Path, state: dict) -> Path:
    p = repo / "data" / "alert_state.json"
    p.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def _read_state(repo: Path) -> dict:
    return json.loads((repo / "data" / "alert_state.json").read_text(encoding="utf-8"))


def _write_fake_upload(repo: Path) -> Path:
    """假上传命令: 每次调用把计数 +1; 前 FAIL_TIMES 次输出 FAILED_FILES 后 rc=1, 之后 rc=0。"""
    f = repo / "fake_upload.sh"
    f.write_text(
        "#!/usr/bin/env bash\n"
        "n=$(cat \"$COUNT_FILE\" 2>/dev/null || echo 0); n=$((n+1)); echo \"$n\" > \"$COUNT_FILE\"\n"
        "echo \"[fake-upload] attempt $n only=${FUND_NAV_RETRY_ONLY_FILES:-}\"\n"
        "if [ \"$n\" -le \"$FAIL_TIMES\" ]; then echo \"FAILED_FILES: $FAIL_FILES\"; exit 1; fi\n"
        "exit 0\n",
        encoding="utf-8")
    f.chmod(0o755)
    return f


def _run_fund_nav(repo: Path, *, fail_times: int, fail_files: str, retry: str = "1"):
    env = {
        **os.environ,
        "REPO": str(repo), "GIT_REPO": str(repo),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "FUND_NAV_UPLOAD_CMD": f"bash {repo / 'fake_upload.sh'}",
        "FUND_NAV_RETRY_DELAY": "0",
        "FUND_NAV_UPLOAD_RETRY": retry,
        "FUND_NAV_NOTIFY_DRY_RUN": "1",         # §18 L48: 零外发
        "FUND_NAV_UPLOAD_LOCK": str(repo / "upload.lock"),
        "WITH_LOCK_NOTIFY_DRY_RUN": "1",
        "COUNT_FILE": str(repo / "attempts.txt"),
        "FAIL_TIMES": str(fail_times),
        "FAIL_FILES": fail_files,
    }
    return subprocess.run(["bash", str(SCRIPTS / "fund_nav_upload_async.sh")],
                          capture_output=True, text=True, timeout=120, env=env, cwd=str(repo))


def _last_log(repo: Path) -> str:
    logs = sorted((repo / "data" / "logs").glob("fund_nav_upload_async_*.log"))
    _chk(bool(logs), "应产生运行日志")
    return logs[-1].read_text(encoding="utf-8", errors="replace")


# ── A. fund-nav 并轮重试 ───────────────────────────────────────────────

def test_a1_retry_then_success_no_alarm(tmp_path):
    repo = _make_repo(tmp_path)
    _write_fake_upload(repo)
    r = _run_fund_nav(repo, fail_times=1, fail_files="12.json, 3.json")
    _chk(r.returncode == 0, f"重试成功应 rc=0, 实际 {r.returncode}: {r.stderr[-400:]}")
    _chk((repo / "attempts.txt").read_text().strip() == "2", "应恰尝试 2 次(首轮失败+并轮重试)")
    log = _last_log(repo)
    _chk("并轮重试成功" in log, "日志应记录并轮重试成功")
    _chk("attempt 2 only=12.json, 3.json" in log,
         "P1-1 返修: 第二轮必须只带首轮失败桶(定向重传), 不是整轮")
    _chk("fund-nav R2 异步上传失败" not in log, "重试成功不得发告警(§18 L48 外发面为零)")
    _chk(not (repo / "data" / "alerts" / "fund_nav_upload_failed.json").exists(),
         "成功后失败清单应被清除")


def test_a2_fail_twice_alarm_and_failed_list(tmp_path):
    repo = _make_repo(tmp_path)
    _write_fake_upload(repo)
    r = _run_fund_nav(repo, fail_times=2, fail_files="12.json, 3.json")
    _chk(r.returncode != 0, "两轮都失败应非零退出")
    _chk((repo / "attempts.txt").read_text().strip() == "2", "应恰尝试 2 次")
    log = _last_log(repo)
    _chk("fund-nav R2 异步上传失败" in log, "失败应发告警(notify --dry-run 只打印)")
    _chk("已并轮重试一次仍失败" in log, "告警正文应说明已重试")
    fp = repo / "data" / "alerts" / "fund_nav_upload_failed.json"
    _chk(fp.exists(), "失败后应落盘失败桶清单")
    data = json.loads(fp.read_text(encoding="utf-8"))
    _chk(data["files"] == ["12.json", "3.json"], f"清单应取最后一轮 FAILED_FILES, 实际 {data['files']}")


def test_a3_retry_disabled_single_attempt(tmp_path):
    repo = _make_repo(tmp_path)
    _write_fake_upload(repo)
    r = _run_fund_nav(repo, fail_times=1, fail_files="0d.json", retry="0")
    _chk(r.returncode != 0, "关重试后首轮失败即失败")
    _chk((repo / "attempts.txt").read_text().strip() == "1", "FUND_NAV_UPLOAD_RETRY=0 只尝试 1 次")
    fp = repo / "data" / "alerts" / "fund_nav_upload_failed.json"
    _chk(fp.exists() and json.loads(fp.read_text())["files"] == ["0d.json"],
         "关重试仍要落盘失败清单供次日优先补传")


# ── B. 失败桶优先补传 ──────────────────────────────────────────────────

def test_b1_prioritize_changed_pure(tmp_path):
    d = tmp_path
    files = [d / n for n in ("00.json", "12.json", "3.json", "ff.json")]
    out = upload_r2._prioritize_changed(files, d, ["ff.json", "12.json"])
    _chk([p.name for p in out[:2]] == ["12.json", "ff.json"], f"失败桶应排最前: {[p.name for p in out]}")
    _chk([p.name for p in out[2:]] == ["00.json", "3.json"], "其余保持字典序")
    _chk(upload_r2._prioritize_changed(files, d, []) == files, "空清单应原样返回")
    _chk(upload_r2._prioritize_changed(files, d, ["nope.json"]) ==
         sorted(files, key=lambda p: p.name), "清单全不命中也应安全(按字典序)")


def test_b2_cmd_fund_nav_passes_priority_and_clears(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    monkeypatch.delenv("FUND_NAV_RETRY_ONLY_FILES", raising=False)
    (repo / "static-site" / "data" / "nav_bucket" / "00.json").write_text("{}", encoding="utf-8")
    fp = repo / "data" / "alerts" / "fund_nav_upload_failed.json"
    fp.write_text(json.dumps({"files": ["00.json"]}), encoding="utf-8")
    monkeypatch.setattr(upload_r2, "STATIC_DIR", repo / "static-site")
    seen = {}

    def fake_inc(local_dir, glob_patterns, r2_prefix, state_name, **kw):
        seen.update(kw)
        return 1, 1, [], []

    monkeypatch.setattr(upload_r2, "_incremental_upload", fake_inc)
    upload_r2.cmd_upload_fund_nav()
    _chk(seen.get("priority_rels") == ["00.json"], f"应把失败清单传入引擎: {seen}")
    _chk(seen.get("only_rels") is None, "正常轮不得开启定向重传")
    _chk(not fp.exists(), "全成功后应删除失败清单")


def test_b4_engine_retry_only_failed_buckets(tmp_path, monkeypatch):
    """P1-1 引擎级用例: 真引擎下第二轮 only_files 只含首轮失败桶, 且不推进全量状态。"""
    import r2_safe_write
    repo = _make_repo(tmp_path)
    nav = repo / "static-site" / "data" / "nav_bucket"
    names = ["00.json", "12.json", "3.json", "aa.json", "ff.json"]
    for n in names:
        (nav / n).write_text(json.dumps({"code": n}), encoding="utf-8")
    monkeypatch.setattr(upload_r2, "STATIC_DIR", repo / "static-site")
    monkeypatch.setenv("ALLOW_FULL_UPLOAD", "1")   # 无状态首轮会被 export-guard L3 拦, 测试放行

    class _SW:
        def __init__(self, *a, **k):
            pass

        def load(self, key):
            return None

    monkeypatch.setattr(r2_safe_write, "SafeWriter", _SW)
    monkeypatch.setattr(r2_safe_write, "protected", lambda key: key.startswith("nav_bucket/"))
    monkeypatch.setattr(upload_r2, "_backup_overwritten_keys", lambda *a, **k: (0, 0, 0, []))
    rounds = []

    def fake_upload_glob(local_dir, glob_patterns, r2_prefix, **opts):
        only = sorted(p.relative_to(local_dir).as_posix() for p in opts["only_files"])
        rounds.append(only)
        if len(rounds) == 1:
            return 3, 5, ["12.json", "3.json"], []     # 首轮 3 成 2 败
        return len(only), len(only), [], []            # 第二轮应只含 2 个失败桶并全成功

    monkeypatch.setattr(upload_r2, "_upload_glob", fake_upload_glob)
    kw = dict(checkpoint_every=500, label="fund-nav")
    with pytest.raises(SystemExit):
        upload_r2._incremental_upload(nav, ["*.json"], "nav_bucket", ".r2_fund_nav_state.json", **kw)
    _chk(rounds[0] == sorted(names), f"首轮应整轮 5 个: {rounds}")
    ret = upload_r2._incremental_upload(
        nav, ["*.json"], "nav_bucket", ".r2_fund_nav_state.json",
        only_rels={"12.json", "3.json"}, **kw)
    _chk(rounds[1] == ["12.json", "3.json"], f"P1-1: 第二轮只传失败桶, 实际 {rounds[1]}")
    _chk(ret[0] == 2 and ret[1] == 2, "第二轮应完成 2/2")
    _chk(not (repo / "data" / ".r2_fund_nav_state.json").exists(),
         "失败桶重传不得推进全量状态清单(下轮正常增量复核)")
    # 指定桶无需重传(已不存在) → 早退, 不再调上传
    before = len(rounds)
    ret2 = upload_r2._incremental_upload(
        nav, ["*.json"], "nav_bucket", ".r2_fund_nav_state.json",
        only_rels={"nope.json"}, **kw)
    _chk(ret2 == (0, 0, [], []) and len(rounds) == before, "指定桶无待传应早退, 不产生空轮上传")


def test_b3_bad_failed_list_fails_open(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    monkeypatch.setattr(upload_r2, "STATIC_DIR", repo / "static-site")
    fp = repo / "data" / "alerts" / "fund_nav_upload_failed.json"
    fp.write_text("{bad json", encoding="utf-8")
    _chk(upload_r2._load_fund_nav_priority() == [], "损坏清单 → []")
    fp.write_text(json.dumps({"files": "00.json"}), encoding="utf-8")
    _chk(upload_r2._load_fund_nav_priority() == [], "files 非 list → []")
    fp.write_text(json.dumps({"files": ["../etc/passwd", "00.json"]}), encoding="utf-8")
    _chk(upload_r2._load_fund_nav_priority() == ["00.json"], "带路径项应被过滤")
    # 显式路径 env 与异步脚本写盘同源(防 REPO 未 export 时两棵树错位)
    alt = tmp_path / "alt.json"
    alt.write_text(json.dumps({"files": ["aa.json"]}), encoding="utf-8")
    monkeypatch.setenv("FUND_NAV_FAILED_LIST_PATH", str(alt))
    _chk(upload_r2._load_fund_nav_priority() == ["aa.json"], "FUND_NAV_FAILED_LIST_PATH 应优先")


# ── C. stale 事件自动关闭 ─────────────────────────────────────────────

NOW = datetime(2026, 11, 30, 12, 0, 0)


def test_c1_sweep_state_producer_rules():
    state = {
        "producer_nextday_plan|operation": {
            "status": "active", "requires_action": True, "event_id": "producer:aa",
            "first_seen": "2026-11-16 22:30:00", "observed_at": "2026-11-16 22:30:00",
            "message": "次日买入计划 R2 上传失败 rc=1 20261116"},
        "producer_s06|fresh": {
            "status": "active", "requires_action": True, "event_id": "producer:bb",
            "observed_at": "2026-11-30 11:00:00"},
        "producer_s06|recovered": {
            "status": "recovered", "requires_action": False, "event_id": "producer:cc",
            "observed_at": "2026-11-01 00:00:00"},
        "producer_s06|no_ts": {"status": "active", "requires_action": True, "event_id": "producer:dd"},
        # P2-2: observed_at 非空但格式坏 → 不得退回很旧的 first_seen 判龄(fail-open 不关闭)
        "producer_s06|bad_obs": {"status": "active", "requires_action": True, "event_id": "producer:ee",
                                 "first_seen": "2026-11-01 00:00:00", "observed_at": "2026-11-16"},
        "overfit_monitor|unit_exit!=0|1": {
            "status": "active", "requires_action": True, "event_id": "schedule:x",
            "first_seen": "2026-11-23 22:00:00"},
        "notify|feishu_config_missing": {"status": "active", "requires_action": True},
    }
    closed = ass.sweep_state(state, NOW, producer_days=3, conclusion_enabled=False)
    keys = [c["key"] for c in closed]
    _chk(keys == ["producer_nextday_plan|operation"], f"只应关超期 producer 键: {keys}")
    e = state["producer_nextday_plan|operation"]
    _chk(e["status"] == "stale_closed" and e["requires_action"] is False, "应标记 stale_closed")
    _chk(e["previous_status"] == "active" and e["stale_closed_reason"] == "no_observation_3d", "留痕字段")
    _chk(e["stale_closed_last_observed"] == "2026-11-16 22:30:00", "保留最后观测时间")
    _chk(e["event_id"] == "producer:aa" and "message" in e, "事件身份/正文保留可反查")
    _chk(state["producer_s06|fresh"]["status"] == "active", "未超期不动")
    _chk(state["producer_s06|recovered"]["status"] == "recovered", "已恢复不动")
    _chk(state["producer_s06|no_ts"]["status"] == "active", "无时间戳 fail-open 不关")
    _chk(state["producer_s06|bad_obs"]["status"] == "active",
         "P2-2: observed_at 非空坏值不得 fallback first_seen 提前关闭")
    _chk(state["overfit_monitor|unit_exit!=0|1"]["status"] == "active", "非 producer/非 conclusion 键不动")
    _chk(state["notify|feishu_config_missing"]["status"] == "active", "notify 自有健康键不动")


def test_c2_conclusion_orphan_rules():
    state = {
        "conclusion_status|87128913": {
            "status": "active", "requires_action": True, "event_id": "schedule:cs",
            "last_alerted": "2026-11-24 03:15:00", "keyword": "conclusion_status"},
    }
    closed = ass.sweep_state(state, NOW, producer_days=3, conclusion_enabled=False)
    _chk([c["kind"] for c in closed] == ["feature_disabled"], "功能关闭时应清理孤儿键")
    _chk(state["conclusion_status|87128913"]["status"] == "stale_closed", "孤儿键标记关闭")
    state2 = {
        "conclusion_status|x": {"status": "active", "requires_action": True,
                                "last_alerted": "2026-11-24 03:15:00"},
    }
    closed2 = ass.sweep_state(state2, NOW, producer_days=3, conclusion_enabled=True)
    _chk(closed2 == [] and state2["conclusion_status|x"]["status"] == "active",
         "功能启用时不得碰 conclusion 键")


def test_c3_run_writes_state_and_audit(tmp_path):
    repo = _make_repo(tmp_path)
    _write_state(repo, {
        "producer_nextday_plan|operation": {
            "status": "active", "requires_action": True, "event_id": "producer:aa",
            "observed_at": "2026-11-16 22:30:00"},
        "other|active": {"status": "active", "requires_action": True,
                         "first_seen": "2026-11-29 00:00:00"},
    })
    closed = ass.run(repo, now=NOW, producer_days=3, conclusion_enabled=False,
                     dry_run=False, send_notice=False)
    _chk([c["key"] for c in closed] == ["producer_nextday_plan|operation"], "应关闭超期事件")
    st = _read_state(repo)
    _chk(st["producer_nextday_plan|operation"]["status"] == "stale_closed", "写回状态文件")
    _chk(st["other|active"]["status"] == "active", "无关键原样")
    audit = (repo / "data" / "alerts" / "stale_sweep.jsonl").read_text(encoding="utf-8").strip().splitlines()
    _chk(len(audit) == 1, "审计应恰 1 行")
    rec = json.loads(audit[0])
    _chk(rec["action"] == "stale_closed" and rec["key"].startswith("producer_nextday_plan|"), "审计字段可反查")


def test_c3b_dry_run_no_write(tmp_path):
    repo = _make_repo(tmp_path)
    before = _write_state(repo, {
        "producer_nextday_plan|operation": {
            "status": "active", "requires_action": True, "event_id": "producer:aa",
            "observed_at": "2026-11-16 22:30:00"},
    }).read_text(encoding="utf-8")
    closed = ass.run(repo, now=NOW, producer_days=3, conclusion_enabled=False, dry_run=True)
    _chk(len(closed) == 1, "dry-run 仍报告将关闭项")
    _chk((repo / "data" / "alert_state.json").read_text(encoding="utf-8") == before, "dry-run 不得写状态")
    _chk(not (repo / "data" / "alerts" / "stale_sweep.jsonl").exists(), "dry-run 不得写审计")


def test_c4_digest_notice_uses_defer_digest(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    calls = []

    def fake_run(cmd, **kw):
        calls.append((cmd, kw))

        class R:
            returncode = 0
            stdout = ""
            stderr = ""
        return R()

    monkeypatch.setattr(ass.subprocess, "run", fake_run)
    ass._digest_notice(repo, {"key": "producer_nextday_plan|operation", "kind": "producer_stale",
                              "age_days": 13.5, "last_observed": "2026-11-16 22:30:00",
                              "event_id": "producer:aa"}, dry_run=False)
    _chk(len(calls) == 1, "应调用一次 notify")
    cmd = calls[0][0]
    _chk("--defer-digest" in cmd, "留痕必须并入当日摘要, 不即时外发")
    _chk("--digest-category" in cmd and "monitor" in cmd, "摘要类别=monitor")
    _chk(not any(a == "--severe" for a in cmd), "不得升级为 critical")
    _chk("--dedup-key" not in cmd and "0" not in cmd[cmd.index("--defer-digest"):],
         "defer-digest 不消费 dedup; 不得再传误导性的 window 0(一次性由状态迁移保证)")
    _body = cmd[3]
    _chk("生产者已停止观测" not in _body, "P2-1: 不得断言生产者已停止观测(成功轮可能不刷观测点)")
    _chk("无新的观测" in _body and "最后一次观测" in _body, "P2-1: 文案只陈述「N 天无新观测」事实")


def test_c4b_digest_disabled_is_loud(tmp_path, monkeypatch, capsys):
    """P2-3: 摘要链路停用 ⇒ 关闭留痕不可见必须显著 stderr, 不静默。"""
    repo = _make_repo(tmp_path)
    calls = []
    monkeypatch.setattr(ass.subprocess, "run", lambda *a, **k: calls.append(a) or type(
        "R", (), {"returncode": 0, "stdout": "", "stderr": ""})())
    monkeypatch.setenv("ALERT_DIGEST_DISABLE", "1")
    r = ass._digest_notice(repo, {"key": "k", "kind": "producer_stale", "age_days": 9,
                                  "last_observed": "2026-11-16 22:30:00", "event_id": "e"}, dry_run=False)
    _chk(r == "digest_disabled" and calls == [], "摘要停用时不调 notify, 返回 digest_disabled")
    _chk("notice-unreachable" in capsys.readouterr().err, "必须打显著 stderr(留痕不可见)")


def test_c6_notice_budget_skips_without_silence(tmp_path, monkeypatch, capsys):
    """P2-4: 摘要留痕总预算用尽 ⇒ 跳过留痕但不静默(状态/审计已落盘)。"""
    repo = _make_repo(tmp_path)
    _write_state(repo, {
        "producer_s06|a": {"status": "active", "requires_action": True, "event_id": "p:a",
                           "observed_at": "2026-11-16 22:30:00"},
        "producer_heartbeat|b": {"status": "active", "requires_action": True, "event_id": "p:b",
                                 "observed_at": "2026-11-16 22:30:00"},
    })
    notified = []
    monkeypatch.setattr(ass, "_digest_notice", lambda *a, **k: notified.append(a[1]["key"]) or "ok")
    closed = ass.run(repo, now=NOW, producer_days=3, conclusion_enabled=False,
                     notice_budget_seconds=0)
    _chk(len(closed) == 2 and notified == [], "预算 0 时不得发送摘要留痕")
    _chk("notice-budget" in capsys.readouterr().err, "预算跳过必须显式 stderr, 不静默")
    _chk(_read_state(repo)["producer_s06|a"]["status"] == "stale_closed", "状态仍应关闭")
    _chk((repo / "data" / "alerts" / "stale_sweep.jsonl").exists(), "审计仍应落盘")


def test_c5_disable_env_noop(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    monkeypatch.setenv("ALERT_STALE_SWEEP_DISABLE", "1")
    rc = ass.main(["--repo", str(repo), "--now", "2026-11-30 12:00:00"])
    _chk(rc == 0, "停用开关下 exit 0")
    _chk(not (repo / "data" / "alert_state.json").exists(), "停用开关下不读不写")


# ── D. failed-units 同集合重复 → 摘要 ──────────────────────────────────

def _sig(items):
    return adr.failed_units_signature(list(items))


def test_d1_repeat_set_digest_window():
    sig = _sig(["云上 failed unit: trade-ops-monitor.service"])
    now = datetime(2026, 11, 30, 12, 0, 0)
    # 首次出现: 无历史 → added 直发
    st = {"prev_signature": "", "items": []}
    _chk(adr.failed_units_daily_judge(st, sig, ["trade-ops-monitor.service"], "2026-11-30", now)
         == (True, "added"), "首现应 added 直发")
    # 7 天内同集合再次 added(振荡 A→∅→A) → 摘要
    st2 = {"prev_signature": "", "items": [],
           "alerted_sigs": [{"sig": sig, "at": "2026-11-28 09:00:00"}]}
    _chk(adr.failed_units_daily_judge(st2, sig, ["trade-ops-monitor.service"], "2026-11-30", now)
         == (True, "repeat-set-digest"), "7 天内重复集合应转摘要")
    # 窗口外 → 视为新事件
    st3 = {"prev_signature": "", "items": [],
           "alerted_sigs": [{"sig": sig, "at": "2026-11-20 09:00:00"}]}
    _chk(adr.failed_units_daily_judge(st3, sig, ["trade-ops-monitor.service"], "2026-11-30", now)
         == (True, "added"), "超 7 天应重新直发")
    # now=None(旧调用口径) → 不判历史, fail-open 直发
    _chk(adr.failed_units_daily_judge(st2, sig, ["trade-ops-monitor.service"], "2026-11-30", None)
         == (True, "added"), "无时钟不判历史")


def test_d2_changed_and_jitter_priority():
    sig = _sig(["云上 failed unit: a.service"])
    now = datetime(2026, 11, 30, 12, 0, 0)
    # 迁移期(无 items): 签名变 + 历史命中 → repeat-set-digest
    st = {"prev_signature": "old", "alerted_sigs": [{"sig": sig, "at": "2026-11-29 10:00:00"}]}
    _chk(adr.failed_units_daily_judge(st, sig, [], "2026-11-30", now) == (True, "repeat-set-digest"),
         "迁移期 changed 同口径")
    # 24h 抖动优先: 同集合二次 added → 静默(不是摘要)
    st2 = {"prev_signature": "", "items": [],
           "last_added_signature": sig, "last_added_at": "2026-11-30 09:00:00",
           "alerted_sigs": [{"sig": sig, "at": "2026-11-30 09:00:00"}]}
    _chk(adr.failed_units_daily_judge(st2, sig, ["a.service"], "2026-11-30", now)
         == (False, "added-jitter"), "24h 内同集合二次 added 应静默")


def test_d3_prune_alerted_sigs():
    prev = {"alerted_sigs": [
        {"sig": "in-window", "at": "2026-11-28 00:00:00"},
        {"sig": "expired", "at": "2026-11-01 00:00:00"},
        {"sig": "bad", "at": "not-a-time"},
    ]}
    out = cfu._prune_alerted_sigs(prev, "new-sig", "2026-11-30 12:00:00", sent=True, reason="added")
    sigs = [x["sig"] for x in out]
    _chk("expired" not in sigs and "bad" not in sigs, "过期/坏行应剔除")
    _chk(sigs == ["in-window", "new-sig"], f"直发轮应追加当前签名: {sigs}")
    # 摘要轮不追加
    out2 = cfu._prune_alerted_sigs(prev, "new-sig", "2026-11-30 12:00:00",
                                   sent=True, reason="repeat-set-digest")
    _chk("new-sig" not in [x["sig"] for x in out2], "摘要轮不得追加直发基准")
    # 上限 20
    many = {"alerted_sigs": [{"sig": f"s{i}", "at": "2026-11-29 00:00:00"} for i in range(30)]}
    out3 = cfu._prune_alerted_sigs(many, "", "2026-11-30 12:00:00", sent=False, reason="shrunk")
    _chk(len(out3) == 20, f"应限制 20 条, 实际 {len(out3)}")


# ── E. 接线 shape 守卫 ─────────────────────────────────────────────────

def test_e1_schedule_monitor_calls_sweep_after_save():
    src = (SCRIPTS / "schedule_monitor.sh").read_text(encoding="utf-8")
    _chk("alert_stale_sweep.py" in src, "schedule_monitor 必须接线 stale sweep")
    last_save = src.rfind("save_alert_state(alert_state)")
    call = src.find("alert_stale_sweep.py")
    _chk(last_save > 0 and call > last_save,
         "sweep 必须排在最后一次 save_alert_state 之后(否则 producer 键被快照覆盖)")
    _chk('"--dry-run"' in src or "'--dry-run'" in src or '"--dry-run"' in src,
         "应支持 ALERT_STALE_SWEEP_DRY_RUN 演练")


def test_e2_fund_nav_python_and_shell_wired():
    sh = (SCRIPTS / "fund_nav_upload_async.sh").read_text(encoding="utf-8")
    _chk("FUND_NAV_UPLOAD_CMD" in sh and "FUND_NAV_RETRY_DELAY" in sh, "shell 应提供重试开关")
    _chk("fund_nav_upload_failed.json" in sh, "shell 应落盘失败桶清单")
    py = (SCRIPTS / "upload_r2.py").read_text(encoding="utf-8")
    _chk("priority_rels" in py and "fund_nav_upload_failed.json" in py,
         "upload_r2 应读失败清单并优先补传")