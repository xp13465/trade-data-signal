# -*- coding: utf-8 -*-
"""verify_backup 证据层判定自测(2026-11-30 体检 b.md P2-2)。

被测面:
  - `scripts/lib/verify_evidence.py::classify` 四态判定(ok / warning / missing / disabled);
  - CLI 输出两行机器可读(VERIFY_EVIDENCE= / VERIFY_EVIDENCE_DETAIL=);
  - `scripts/verify_backup.sh` 接线: 调判定器并把 warning 写日志/告警正文, **不改退出码**。

依据: 11-29 verify 日志结论「✓ 通过」而同轮 evidence JSON 为
  `status=unknown / restore_status=not_verified / reason=capture_manifest_unconfigured`,
  退出码仍 0 —— 「校验通过」与「恢复链条机器可核」不是一回事, 需要一条显式 warning。

零外发: 本测试只跑纯函数 + CLI, 不执行 verify_backup.sh 主体、不调 notify(§18 L48)。
无时敏: 不依赖当前日期(§18 L51)。
"""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
import verify_evidence as ve  # noqa: E402


def _emit(**kw):
    return json.dumps(kw)


def test_validated_is_ok():
    r = ve.classify(_emit(status="unknown", restore_status="validated",
                          reason="isolated_validator_only_remote_and_production_consumer_unknown",
                          receipt={"status": "unknown"}), 0)
    assert r["state"] == "ok", r
    assert "restore_status=validated" in r["detail"]


def test_capture_manifest_unconfigured_is_warning_not_ok():
    """11-29 生产实际形态: status unknown + not_verified + rc0 必须给 warning。"""
    raw = _emit(status="unknown", restore_status="not_verified", remote_coverage="unknown",
                reason="capture_manifest_unconfigured", receipt={"status": "unknown"})
    r = ve.classify(raw, 0)
    assert r["state"] == "warning", r
    assert "capture_manifest_unconfigured" in r["detail"]
    assert r["status"] == "unknown" and r["restore_status"] == "not_verified"


def test_restore_failure_is_warning():
    r = ve.classify(_emit(status="failure", reason="restore_rejected:RuntimeError",
                          restore_status="not_verified"), 1)
    assert r["state"] == "warning"


def test_receipt_metadata_failure_is_warning_even_with_validated_local():
    r = ve.classify(_emit(status="unknown", restore_status="validated",
                          receipt={"status": "metadata_failure"}), 0)
    assert r["state"] == "warning"


def test_nonzero_rc_is_warning():
    r = ve.classify(_emit(status="unknown", restore_status="validated"), 2)
    assert r["state"] == "warning"


def test_missing_or_malformed_is_missing():
    assert ve.classify("", 0)["state"] == "missing"
    assert ve.classify("not json\n{broken", 0)["state"] == "missing"


def test_last_json_line_wins_and_log_noise_tolerated():
    raw = 'some log line\n{"status":"disabled"}\n{"status":"unknown","restore_status":"validated"}'
    assert ve.classify(raw, 0)["state"] == "ok"


def test_disabled_flag():
    assert ve.classify('{"status":"disabled"}', 0)["state"] == "disabled"


def test_cli_prints_machine_lines(tmp_path):
    f = tmp_path / "evidence.json"
    f.write_text(_emit(status="unknown", restore_status="not_verified",
                       reason="capture_manifest_unconfigured"), encoding="utf-8")
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "lib" / "verify_evidence.py"), str(f), "0"],
                       text=True, capture_output=True, timeout=20)
    assert r.returncode == 0, r.stderr
    assert "VERIFY_EVIDENCE=warning" in r.stdout
    assert "VERIFY_EVIDENCE_DETAIL=status=unknown" in r.stdout


def test_cli_missing_file_reports_missing(tmp_path):
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "lib" / "verify_evidence.py"),
                        str(tmp_path / "nope.json"), "0"],
                       text=True, capture_output=True, timeout=20)
    assert r.returncode == 0
    assert "VERIFY_EVIDENCE=missing" in r.stdout


def test_verify_backup_wiring_static_guard():
    """接线守卫: 判定器被调用 + 机器行输出 + 告警正文点名证据层; 且旧「静默 unknown 即 exit0」的
    C4 段(只有 >>LOG 无判定)已不存在。源码形状守卫(§18 L52 同精神)。"""
    src = (ROOT / "scripts" / "verify_backup.sh").read_text(encoding="utf-8")
    assert "scripts/lib/verify_evidence.py" in src
    assert 'echo "VERIFY_EVIDENCE=${VERIFY_EVIDENCE}"' in src
    assert "证据层提醒(warning, 不计入退出码)" in src
    assert 'BODY="$BODY<br>证据层：' in src
    # 旧段: 直接把 benefit_restore 输出丢日志、无判定
    assert '"$TMPDIR/benefit-restore" >> "$LOG" 2>&1' not in src
    # 判定不得改变退出码: 证据分支内不许出现 RC=1 / exit
    start = src.index("# ---- 5c. C4 证据层判定")
    end = src.index("# ---- 6. 失败告警 ----")
    block = src[start:end]
    assert "RC=1" not in block and " exit " not in block


def test_fixture_evidence_shape_matches_real_benefit_restore_output():
    """夹具形态对齐生产: 未配置 manifest 时 benefit_restore main() 构造的字段集合。
    防止只测自己编的 JSON、真实字段漂移后判定失真(L49 假样本养绿同族)。"""
    raw = (ROOT / "ops" / "monitoring" / "benefit_restore.py").read_text(encoding="utf-8")
    assert 'result = {"status": "unknown", "reason": "capture_manifest_unconfigured", "restore_status": "not_verified"' in raw
    assert '"remote_coverage": "unknown", "attempt_id": str(uuid.uuid4()), "evaluated_at": now()}' in raw