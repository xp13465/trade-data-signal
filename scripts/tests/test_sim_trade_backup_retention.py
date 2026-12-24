# -*- coding: utf-8 -*-
"""G4: sim_trade 备份链 + 留存巡检 + 月度归档 用例。

- check_sim_trade_retention.py: 三层判定(备份存在/JSONL 月份连续/行数单调)正反例; --dump 纯判定。
- archive_sim_trade_logs.py: 月度收集/打包清单/幂等跳过/上传后大小核对(全走假 S3, 零网络)。"""
import hashlib
import json
import sqlite3
import sys
import tarfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import archive_sim_trade_logs as arch  # noqa: E402
import check_sim_trade_retention as ret  # noqa: E402

TODAY = "20261203"


# ---------------------------------------------------------------- retention judge
def _ev(**kw):
    base = {"today": TODAY, "max_age_days": 2, "db_present": True,
            "live_counts": {t: 10 for t in ret.TABLES},
            "backup_counts": {t: 9 for t in ret.TABLES},
            "backup_file": "sim_trade_20261202_2100.db",
            "log_dates": ["20261130", "20261201", "20261202"],
            "r2_keys": ["backup/sim_trade_20261202.db.gz"], "r2_error": None}
    base.update(kw)
    return base


def test_all_layers_ok():
    rc, ok, fails = ret.judge(_ev())
    assert rc == 0 and not fails and len(ok) == 3


def test_no_r2_backup_is_fail_not_green():
    rc, _ok, fails = ret.judge(_ev(r2_keys=[]))
    assert rc == 1 and any("无备份" in f for f in fails)


def test_stale_backup_is_fail():
    rc, _ok, fails = ret.judge(_ev(r2_keys=["backup/sim_trade_20261120.db.gz"]))
    assert rc == 1 and any("落后" in f for f in fails)


def test_r2_error_is_unknown():
    rc, _ok, fails = ret.judge(_ev(r2_error="TimeoutError: x"))
    assert rc == 2 and any("无法判定" in f for f in fails)


def test_skip_r2_is_unknown_not_pass():
    rc, _ok, fails = ret.judge(_ev(r2_keys=None))
    assert rc == 2 and any("未验证" in f for f in fails)


def test_no_logs_is_fail():
    rc, _ok, fails = ret.judge(_ev(log_dates=[]))
    assert rc == 1 and any("无日志" in f for f in fails)


def test_month_gap_is_fail():
    rc, _ok, fails = ret.judge(_ev(log_dates=["20261031", "20261201"]))
    assert rc == 1 and any("缺 202611" in f for f in fails)


def test_stale_newest_log_month_is_fail():
    """F4: 日志整体停写(最新月远旧于上一自然月)必须 FAIL, 不能因「中间连续」判绿。"""
    rc, _ok, fails = ret.judge(_ev(log_dates=["20260101", "20260201"]))
    assert rc == 1 and any("落后于上一自然月" in f for f in fails)


def test_stale_check_silent_without_today():
    """无 today 注入时不做最新月断言(按已有证据判定), 不因缺时钟误报。"""
    rc, _ok, fails = ret.judge(_ev(log_dates=["20260101", "20260201"], today=None))
    assert rc == 0 and not any("落后于上一自然月" in f for f in fails)


def test_sim_log_stop_not_masked_by_fresh_audit_logs():
    """模拟交易日志停写时,即使 exec_audit 还在写,也必须 FAIL(两族分开判)。"""
    rc, ok, fails = ret.judge(_ev(log_dates=["20260101", "20260201"],
                                  audit_dates=["20261201", "20261202"]))
    assert rc == 1
    assert any("模拟交易日志" in f and "落后于上一自然月" in f for f in fails), fails
    assert any("exec_audit 日志 月份连续" in line for line in ok), ok


def test_audit_gap_fails_separately():
    rc, _ok, fails = ret.judge(_ev(audit_dates=["20261031", "20261201"]))
    assert rc == 1 and any("exec_audit 日志 月份断档" in f and "202611" in f for f in fails)


def test_broker_io_gap_fails_separately():
    """批 7:券商 IO 日志族单独判缺月,不能被模拟交易/审计日志的日期并集掩盖。"""
    rc, _ok, fails = ret.judge(_ev(broker_dates=["20261031", "20261201"]))
    assert rc == 1
    assert any("exec_broker_io 日志 月份断档" in f and "202611" in f for f in fails), fails


def test_broker_io_absent_is_not_failure():
    """从未产生券商 IO 日志(新功能首日/长期未跑)记「无」,不误报断档。"""
    rc, ok, fails = ret.judge(_ev(broker_dates=[]))
    assert rc == 0 and not fails
    assert any("exec_broker_io 日志: 无" in line for line in ok), ok


def test_collect_evidence_parses_real_monthly_broker_files(tmp_path):
    """批 7 返修:真实月粒度文件名 `exec_broker_io_YYYYMM.jsonl` 必须被收集解析。

    修前 `_log_dates` 用 \\d{8} 解析 6 位月份恒返回 [],导致 broker 覆盖为空转;
    本用例直接放真实文件名 + 走 collect_evidence,不经 judge 合成 dates 绕过。
    """
    logs = tmp_path / "data" / "logs"
    logs.mkdir(parents=True)
    (logs / "exec_broker_io_202611.jsonl").write_text("", encoding="utf-8")
    (logs / "exec_broker_io_202612.jsonl").write_text("", encoding="utf-8")
    ev = ret.collect_evidence(tmp_path, skip_r2=True, max_age_days=2, today=TODAY)
    assert ev["broker_dates"] == ["202611", "202612"], ev["broker_dates"]


def test_real_monthly_broker_files_detect_gap_end_to_end(tmp_path):
    """真实文件名 202609/202611(缺 202610)→ collect_evidence → judge 必须判缺月 FAIL。"""
    logs = tmp_path / "data" / "logs"
    logs.mkdir(parents=True)
    (logs / "exec_broker_io_202609.jsonl").write_text("", encoding="utf-8")
    (logs / "exec_broker_io_202611.jsonl").write_text("", encoding="utf-8")
    ev = ret.collect_evidence(tmp_path, skip_r2=True, max_age_days=2, today=TODAY)
    rc, _ok, fails = ret.judge(ev)
    assert rc == 1
    assert any("exec_broker_io 日志 月份断档" in f and "202610" in f for f in fails), fails


def test_real_monthly_broker_files_detect_stop_end_to_end(tmp_path):
    """真实文件名 202601/202602(today=20261203)→ judge 必须判券商 IO 日志停写 FAIL。"""
    logs = tmp_path / "data" / "logs"
    logs.mkdir(parents=True)
    (logs / "exec_broker_io_202601.jsonl").write_text("", encoding="utf-8")
    (logs / "exec_broker_io_202602.jsonl").write_text("", encoding="utf-8")
    ev = ret.collect_evidence(tmp_path, skip_r2=True, max_age_days=2, today=TODAY)
    rc, _ok, fails = ret.judge(ev)
    assert rc == 1
    assert any("exec_broker_io 日志 最新日志月 202602 落后于上一自然月 202611" in f
               for f in fails), fails


def test_no_audit_key_keeps_legacy_behavior():
    rc, ok, fails = ret.judge(_ev())
    assert rc == 0 and not fails and len(ok) == 3


def test_prev_month_helper():
    assert ret.prev_month("20261203") == "202611"
    assert ret.prev_month("20260105") == "202512"
    assert ret.prev_month("bad") is None


def test_no_local_backup_is_fail():
    rc, _ok, fails = ret.judge(_ev(backup_counts={}))
    assert rc == 1 and any("无备份" in f for f in fails)


def test_definitive_failure_outranks_unknown():
    """R2 未验证(2) + 本地无备份(1) ⇒ 必须报 1(确有缺失), 不许被「未知」掩盖。"""
    rc, _ok, fails = ret.judge(_ev(r2_keys=None, backup_counts={}))
    assert rc == 1 and any("无备份" in f for f in fails)


def test_row_regression_fails():
    live = {t: 10 for t in ret.TABLES}
    live["sim_trade_fill"] = 3
    rc, _ok, fails = ret.judge(_ev(live_counts=live))
    assert rc == 1 and any("行数回退" in f and "sim_trade_fill" in f for f in fails)


def test_missing_table_counts_unknown_fail():
    live = {t: 10 for t in ret.TABLES}
    live["sim_trade_event"] = None
    rc, _ok, fails = ret.judge(_ev(live_counts=live))
    assert rc == 1 and any("表缺失" in f for f in fails)


def test_missing_months_helper():
    assert ret.missing_months(["20260101", "20260301"]) == ["202602"]
    assert ret.missing_months(["20261201"]) == []


# ---------------------------------------------------------------- retention CLI
def test_cli_dump_roundtrip(tmp_path, capsys):
    ev = tmp_path / "ev.json"
    ev.write_text(json.dumps(_ev()), encoding="utf-8")
    rc = ret.main(["--dump", str(ev), "--today", TODAY])
    out = capsys.readouterr().out
    assert rc == 0 and "SIM_RETENTION_OK" in out


def test_cli_real_db_without_backups(tmp_path):
    (tmp_path / "data").mkdir()
    con = sqlite3.connect(tmp_path / "data" / "sim_trade.db")
    for t in ret.TABLES:
        con.execute(f'CREATE TABLE "{t}" (id INTEGER)')
    con.commit(); con.close()
    (tmp_path / "data" / "logs").mkdir()
    (tmp_path / "data" / "logs" / "sim_trade_run_20261202.jsonl").write_text("{}\n")
    rc = ret.main(["--repo", str(tmp_path), "--skip-r2", "--today", TODAY])
    assert rc in (1, 2)  # 无本地备份 ⇒ FAIL; R2 未验证 ⇒ 至少 2, 绝不当 0


# ------------------------------------------------- 挂载: schedule_monitor 尾部(P0-5a)
def test_schedule_monitor_invokes_retention_daily_after_2130():
    src = (SCRIPTS / "schedule_monitor.sh").read_text(encoding="utf-8")
    assert "check_sim_trade_retention.py" in src
    # 取真实调用行(注释里也提到文件名, 不能按首次出现定位)
    idx = src.index('"check_sim_trade_retention.py"),')
    tail = src[idx: idx + 400]
    assert "--repo" in tail and "--notify" in tail
    # 外层 timeout 必须 > 检查器内 notify 子进程 60s, 留梯度(L55)
    assert "timeout=180" in tail, tail
    # 21:30 后才跑(备份链 21:00 热备之后) + 每日一次门控键
    blk = src[idx - 900: idx + 1200]
    assert "sim_retention|daily" in blk
    assert "(21, 30)" in blk
    # rc!=0 不得当健康, 且未送达要重试
    assert "SIM_RETENTION_NOTIFY_SENT" in blk


def test_cli_notify_fail_sends_critical_with_date_key(tmp_path, capsys):
    """rc=1 ⇒ critical 直发, 稳定键 sim_retention_fail|{today}(86400 每日一条)。"""
    ev = tmp_path / "ev.json"
    ev.write_text(json.dumps(_ev(r2_keys=[])), encoding="utf-8")
    stub = tmp_path / "notify.py"
    stub.write_text("import sys\nprint('[notify] 汇总：已发出 email/feishu', file=sys.stderr)\n",
                    encoding="utf-8")
    rc = ret.main(["--dump", str(ev), "--today", TODAY, "--notify",
                   "--notify-script", str(stub)])
    out = capsys.readouterr().out
    assert rc == 1
    assert f"SIM_RETENTION_NOTIFY_SENT key=sim_retention_fail|{TODAY}" in out, out


def test_cli_notify_unknown_uses_unobservable_key(tmp_path, capsys):
    ev = tmp_path / "ev.json"
    ev.write_text(json.dumps(_ev(r2_keys=None)), encoding="utf-8")
    stub = tmp_path / "notify.py"
    stub.write_text("import sys\nprint('[notify] 汇总：已发出 email/feishu', file=sys.stderr)\n",
                    encoding="utf-8")
    rc = ret.main(["--dump", str(ev), "--today", TODAY, "--notify",
                   "--notify-script", str(stub)])
    out = capsys.readouterr().out
    assert rc == 2
    assert f"SIM_RETENTION_NOTIFY_SENT key=sim_retention_unobservable|{TODAY}" in out, out


def test_cli_notify_not_sent_reports_retry_not_silent(tmp_path, capsys):
    """通知全渠道失败 ⇒ 必须打 NOTIFY_FAILED(下轮重试), 不许伪装成已送达。"""
    ev = tmp_path / "ev.json"
    ev.write_text(json.dumps(_ev(r2_keys=[])), encoding="utf-8")
    stub = tmp_path / "notify.py"
    stub.write_text("import sys\nprint('[notify] 汇总：全部渠道未发出（email: x）',"
                    " file=sys.stderr)\n", encoding="utf-8")
    rc = ret.main(["--dump", str(ev), "--today", TODAY, "--notify",
                   "--notify-script", str(stub)])
    out = capsys.readouterr().out
    assert rc == 1
    assert "SIM_RETENTION_NOTIFY_FAILED" in out and "NOTIFY_SENT" not in out, out


def test_cli_dry_without_notify_prints_would_notify(tmp_path, capsys):
    ev = tmp_path / "ev.json"
    ev.write_text(json.dumps(_ev(r2_keys=None)), encoding="utf-8")
    rc = ret.main(["--dump", str(ev), "--today", TODAY])
    out = capsys.readouterr().out
    assert rc == 2
    assert f"WOULD_NOTIFY key=sim_retention_unobservable|{TODAY} tier=critical" in out, out


def test_corrupt_backup_db_is_unobservable_not_crash(tmp_path, capsys):
    """F1(2026-12-24 审查): 备份库损坏 → rc=2 + unobservable 告警, 不许 traceback 逃逸成 rc=1
    (逃逸成 1 时 schedule_monitor 会谎报「已 critical 直发」而实际什么都没发)。"""
    import sqlite3 as _sq
    (tmp_path / "data" / "logs").mkdir(parents=True)
    (tmp_path / "data" / "backups").mkdir(parents=True)
    con = _sq.connect(tmp_path / "data" / "sim_trade.db")
    for t in ret.TABLES:
        con.execute(f'CREATE TABLE "{t}" (id INTEGER)')
    con.commit()
    con.close()
    (tmp_path / "data" / "logs" / "sim_trade_run_20261202.jsonl").write_text("{}\n")
    # 垃圾字节冒充备份库: 首条 SELECT 必抛 DatabaseError(file is not a database)
    (tmp_path / "data" / "backups" / "sim_trade_20261202_2100.db").write_bytes(b"not a sqlite db")
    stub = tmp_path / "notify.py"
    stub.write_text("import sys\nprint('[notify] 汇总：已发出 email/feishu', file=sys.stderr)\n",
                    encoding="utf-8")
    rc = ret.main(["--repo", str(tmp_path), "--skip-r2", "--today", TODAY,
                   "--notify", "--notify-script", str(stub)])
    out = capsys.readouterr()
    assert rc == 2, out
    assert "SIM_RETENTION_UNKNOWN 无法判定" in out.err, out.err
    assert f"SIM_RETENTION_NOTIFY_SENT key=sim_retention_unobservable|{TODAY}" in out.out, out.out


# ---------------------------------------------------------------- archive
def _logs(log_dir: Path, dates):
    log_dir.mkdir(parents=True, exist_ok=True)
    for d in dates:
        (log_dir / f"sim_trade_run_{d}.jsonl").write_text('{"stage": "signal"}\n')
        (log_dir / f"sim_trade_trigger_{d}.jsonl").write_text('{"trigger_id": "t"}\n')


def test_collect_month_files_only_completed_month(tmp_path):
    log_dir = tmp_path / "logs"
    _logs(log_dir, ["20261129", "20261130", "20261201"])
    files = arch.collect_month_files(log_dir, "202611")
    assert len(files) == 4 and all("202611" in p.name for p in files)
    assert arch.collect_month_files(log_dir, "202610") == []


def test_build_archive_manifest_and_content(tmp_path):
    log_dir = tmp_path / "logs"
    _logs(log_dir, ["20261129", "20261130"])
    files = arch.collect_month_files(log_dir, "202611")
    out = tmp_path / "a.tar.gz"
    manifest = arch.build_archive(files, out)
    assert manifest["count"] == 4
    with tarfile.open(out) as tar:
        names = set(tar.getnames())
        assert "MANIFEST.txt" in names and files[0].name in names
        data = tar.extractfile("MANIFEST.txt").read()
    m = json.loads(data)
    assert m["count"] == 4
    rec = next(x for x in m["files"] if x["name"] == files[0].name)
    assert rec["sha256"] == hashlib.sha256(files[0].read_bytes()).hexdigest()


def test_archive_dry_run_never_uploads(tmp_path, monkeypatch, capsys):
    log_dir = tmp_path / "logs"
    _logs(log_dir, ["20261129"])
    called = []
    monkeypatch.setattr(arch, "object_exists", lambda key: called.append(key) or False)
    rc = arch.main(["--repo", str(tmp_path), "--log-dir", str(log_dir),
                    "--month", "202611", "--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0 and "ARCHIVE_DRY_RUN" in out and not called


def test_archive_no_logs_returns_nonzero(tmp_path, capsys):
    """F4: 空月 = 留存断档, 必须非零让调用方告警(旧实现 rc=0 判绿)。"""
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    rc = arch.main(["--repo", str(tmp_path), "--log-dir", str(log_dir), "--month", "202611"])
    assert rc == 1 and "ARCHIVE_NO_LOGS" in capsys.readouterr().out


def test_archive_idempotent_skip(tmp_path, monkeypatch, capsys):
    log_dir = tmp_path / "logs"
    _logs(log_dir, ["20261129"])
    monkeypatch.setattr(arch, "object_exists", lambda key: True)
    rc = arch.main(["--repo", str(tmp_path), "--log-dir", str(log_dir), "--month", "202611"])
    assert rc == 0 and "ARCHIVE_SKIP" in capsys.readouterr().out


def test_archive_upload_verifies_size(tmp_path, monkeypatch, capsys):
    log_dir = tmp_path / "logs"
    _logs(log_dir, ["20261129"])
    monkeypatch.setattr(arch, "object_exists", lambda key: False)
    seen = {}

    def fake_upload(local, key):
        seen["key"] = key
        seen["bytes"] = local.stat().st_size
        return True, f"test-bucket/{key} {local.stat().st_size}B"

    monkeypatch.setattr(arch, "upload_archive", fake_upload)
    rc = arch.main(["--repo", str(tmp_path), "--log-dir", str(log_dir), "--month", "202611"])
    out = capsys.readouterr().out
    assert rc == 0 and "ARCHIVE_OK" in out
    assert seen["key"] == "sim_trade_logs/202611/sim_trade_logs_202611.tar.gz"


def test_archive_rejects_current_month(tmp_path, capsys):
    rc = arch.main(["--repo", str(tmp_path), "--month", "202612",
                    "--now", "2026-12-03T23:10:00+08:00"])  # 冻结时钟(L51)
    out = capsys.readouterr().out
    assert rc == 2 and "ARCHIVE_ERROR" in out


def test_archive_default_month_is_previous(tmp_path, capsys):
    log_dir = tmp_path / "logs"
    _logs(log_dir, ["20261115"])
    rc = arch.main(["--repo", str(tmp_path), "--log-dir", str(log_dir), "--dry-run",
                    "--now", "2026-12-03T23:10:00+08:00"])
    out = capsys.readouterr().out
    assert rc == 0 and "month=202611" in out