# -*- coding: utf-8 -*-
"""备份链告警风暴 P0 自验(2026-11-28)。

覆盖任务书三项 + §5.7 证据用例:
  1. 大库 multipart 断点续传 + 网络失败分类: 第 2 片抛 SSLEOF → 进度落盘(1/3 片在);
     重跑 ListParts 对账 → 只补第 2 片, 不重传 1/3; 成功后台账清零。
  2. 小库空间: 新估算=快照 raw + 64MiB(gz 走内存); 空间极小时无 proof 走 serialize
     全内存路径, 有 proof 抛 InsufficientTempSpace; cmd_upload_db 记「远端上传降级」,
     本地库文件原样不动。
  3. 告警合并: 备份链统一告警状态机——首轮 warning/一条、连续 2 轮 severe、成功清零;
     backup_db.sh 端到端: upload+verify 双失败只发 1 条且正文含 verify 合并结果,
     verify 被抑制(VERIFY_NOTIFY_SUPPRESS=1), 第三轮成功零告警。

零外发(L48): s3_request/notify/upload/verify 全部替身, 不触网、不发真通知。
"""
from __future__ import annotations

import gzip
import json
import os
import shutil
import sqlite3
import ssl
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
import upload_r2 as ur  # noqa: E402
import backup_alert_state as bas  # noqa: E402


# ══════════════════ 1. multipart 断点续传 ══════════════════
class FakeMultipart:
    def __init__(self):
        self.calls = []
        self.server_parts = {}
        self.fail_parts = set()
        self.lock = threading.Lock()

    def __call__(self, method, key, payload=b"", query="", bucket=None, content_type=None,
                 with_headers=False, keep_alive=False, extra_headers=None, progress_label=None):
        self.calls.append({"method": method, "query": query, "payload": payload})
        if method == "POST" and query == "uploads=":
            return 200, b"<InitiateMultipartUploadResult><UploadId>uid-1</UploadId></InitiateMultipartUploadResult>"
        if method == "GET" and "uploadId=" in query:
            body = "".join(
                f"<Part><PartNumber>{pn}</PartNumber><ETag>{etag}</ETag></Part>"
                for pn, etag in sorted(self.server_parts.items()))
            return 200, f"<ListPartsResult>{body}</ListPartsResult>".encode()
        if method == "PUT" and "partNumber=" in query:
            pn = int(query.split("partNumber=")[1].split("&")[0])
            if pn in self.fail_parts:
                raise ssl.SSLEOFError(8, "EOF occurred in violation of protocol")
            with self.lock:
                self.server_parts[pn] = payload
            return 200, b"", {"ETag": f'"e{pn}"'}
        if method == "POST" and "uploadId=" in query:
            return 200, b"<CompleteMultipartUploadResult/>"
        if method == "DELETE":
            return 204, b""
        raise AssertionError(f"未预期请求 {method} {query}")


def _part_puts(fake):
    return [int(c["query"].split("partNumber=")[1].split("&")[0])
            for c in fake.calls if c["method"] == "PUT" and "partNumber=" in c["query"]]


def test_multipart_resume_after_ssleof(tmp_path, monkeypatch):
    monkeypatch.setenv("REPO", str(tmp_path))
    monkeypatch.setattr(ur, "_MULTIPART_PART_SIZE", 4)
    src = b"abcdefghijkl"          # 12B → 3 片
    read = lambda off, n: src[off:off + n]  # noqa: E731
    identity = {"path": str(tmp_path / "x.gz"), "size": len(src), "mtime_ns": 1}

    fake = FakeMultipart()
    fake.fail_parts = {2}
    monkeypatch.setattr(ur, "s3_request", fake)
    st, data = ur._multipart_upload("large.gz", len(src), read, "application/gzip",
                                    bucket="bk", resume_identity=identity)
    assert st in (500, 503) and b"network" in data, (st, data)

    state = json.loads((tmp_path / "data" / ".r2_multipart_resume.json").read_text())
    entry = state["bk/large.gz"]
    assert sorted(int(pn) for pn in entry["parts"]) == [1, 3], entry   # 已完成分片落盘
    assert entry["upload_id"] == "uid-1"

    # 重跑: 同一服务端分片池 → ListParts 对账后只补 2
    fake2 = FakeMultipart()
    fake2.server_parts = dict(fake.server_parts)
    monkeypatch.setattr(ur, "s3_request", fake2)
    st2, _ = ur._multipart_upload("large.gz", len(src), read, "application/gzip",
                                  bucket="bk", resume_identity=identity)
    assert st2 == 200
    assert _part_puts(fake2) == [2], fake2.calls        # 1/3 未重传
    assert fake2.server_parts[2] == src[4:8]
    # 成功后续传台账清零
    state_after = json.loads((tmp_path / "data" / ".r2_multipart_resume.json").read_text())
    assert "bk/large.gz" not in state_after


def test_multipart_network_failure_classified():
    assert ur._classify_transfer_error(exc=ssl.SSLEOFError(8, "EOF")) == "network"
    assert ur._classify_transfer_error(status=503) == "network"
    assert ur._classify_transfer_error(status=403) == "data"
    assert ur._classify_transfer_error(detail="part 2 读取不完整") == "unknown"


# ══════════════════ 2. 小库空间/流式 ══════════════════
def _make_db(path: Path, rows=50):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    con.executemany("INSERT INTO t (v) VALUES (?)", [(f"v{i}",) for i in range(rows)])
    con.commit()
    con.close()
    return path


def test_small_db_streaming_estimate_uses_raw_plus_reserve(tmp_path, monkeypatch):
    db = _make_db(tmp_path / "sentiment.db")
    raw = db.stat().st_size
    free = raw + ur._SMALL_DB_SNAPSHOT_RESERVE + 1
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10**12, 0, free))
    payload = ur._snapshot_gz_payload(db)
    assert gzip.decompress(payload)[:16] == b"SQLite format 3\x00"
    # 旧公式 raw*2+64MiB+raw//100 会判不足, 新口径(仅快照 raw+64MiB)应通过
    assert free < raw * 2 + ur._SMALL_DB_SNAPSHOT_RESERVE + raw // 100


def test_small_db_space_low_without_proof_uses_serialize(tmp_path, monkeypatch):
    db = _make_db(tmp_path / "sentiment.db")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10**12, 0, 1))
    payload = ur._snapshot_gz_payload(db, source=None)
    assert gzip.decompress(payload)[:16] == b"SQLite format 3\x00"


def test_small_db_space_low_with_proof_raises_degraded(tmp_path, monkeypatch):
    db = _make_db(tmp_path / "sentiment.db")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10**12, 0, 1))
    source = {"run_id": "r", "name": "sentiment", "bucket": "b",
              "key": "backup/sentiment_20260101.db.gz"}
    with pytest.raises(ur.InsufficientTempSpace, match="insufficient temporary space"):
        ur._snapshot_gz_payload(db, source=source)


def test_cmd_upload_db_space_degraded_not_data_failure(tmp_path, monkeypatch):
    repo = tmp_path
    data = repo / "data"
    data.mkdir()
    for name in ("sentiment", "etf_national_team", "stock_daily"):
        _make_db(data / f"{name}.db")
    proof = data / "logs" / "proof.json"
    proof.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("REPO", str(repo))
    monkeypatch.setenv("R2_DB_BACKUP_PROOF", str(proof))
    monkeypatch.setenv("R2_DB_BACKUP_RUN_ID", "run-x")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10**12, 0, 1))
    calls = []
    monkeypatch.setattr(ur, "s3_request", lambda *a, **k: calls.append(a) or (200, b""))
    monkeypatch.setattr(ur, "_maybe_upload_weekly", lambda *a, **k: None)
    monkeypatch.setattr(ur, "_maybe_upload_monthly", lambda *a, **k: None)
    monkeypatch.setattr(ur, "_prune_r2_backup", lambda *a, **k: None)
    with pytest.raises(SystemExit) as error:
        ur.cmd_upload_db()
    assert error.value.code == 1
    assert calls == []                                   # 没上传任何东西(零外发)
    receipt = json.loads(proof.read_text())
    assert receipt["complete"] is False
    names = {d["name"] for d in receipt["degraded"]}
    assert names == {"sentiment", "etf_national_team", "stock_daily"}
    assert all(d["kind"] == "space" and d["local_backup"] == "ok" for d in receipt["degraded"])
    # 本地热备源库原样不动(降级只影响远端)
    assert (data / "sentiment.db").stat().st_size > 0


# ══════════════════ 3. 告警合并状态机 ══════════════════
def test_backup_alert_merge_and_escalation(tmp_path):
    state = tmp_path / "streak.json"
    d1 = bas.evaluate(state, local_rc=0, upload_rc=1, verify_rc=1)
    assert d1["notify"] is True and d1["severity"] == "warning" and d1["streak"] == 1
    assert d1["local_ok"] is True
    d2 = bas.evaluate(state, local_rc=0, upload_rc=1, verify_rc=1)
    assert d2["severity"] == "severe" and d2["streak"] == 2
    d3 = bas.evaluate(state, local_rc=0, upload_rc=0, verify_rc=0)
    assert d3["notify"] is False and d3["streak"] == 0
    assert json.loads(state.read_text())["consecutive_failures"] == 0
    # 纯降级(本地成功/远端空间不足)也算失败一轮, 但仍是 warning
    d4 = bas.evaluate(state, 0, 1, 0, degraded=[{"name": "sentiment", "kind": "space"}])
    assert d4["notify"] is True and d4["severity"] == "warning"
    assert "degraded:sentiment:space" in d4["reasons"]


# ══════════════════ 4. backup_db.sh 端到端(一条告警) ══════════════════
def _write_exec(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _setup_backup_repo(tmp_path: Path):
    repo = tmp_path / "repo"
    (repo / "data").mkdir(parents=True)
    for name in ("sentiment", "etf_national_team", "stock_daily"):
        _make_db(repo / "data" / f"{name}.db")
    scripts = repo / "scripts"
    (scripts / "lib").mkdir(parents=True)
    shutil.copyfile(ROOT / "scripts" / "backup_db.sh", scripts / "backup_db.sh")
    shutil.copyfile(ROOT / "scripts" / "lib" / "repo_paths.sh", scripts / "lib" / "repo_paths.sh")
    shutil.copyfile(ROOT / "scripts" / "lib" / "backup_alert_state.py",
                    scripts / "lib" / "backup_alert_state.py")
    (scripts / "upload_r2.py").write_text(
        "import os, sys\nsys.exit(int(os.environ.get('STUB_UPLOAD_RC', '1')))\n")
    _write_exec(scripts / "verify_backup.sh", """#!/bin/bash
printf '%s' "${VERIFY_NOTIFY_SUPPRESS:-0}" > "$STUB_SUPPRESS_FILE"
exit "${STUB_VERIFY_RC:-1}"
""")
    notify_log = tmp_path / "notify.log"
    (scripts / "notify.py").write_text(
        "import json, os, sys\n"
        "open(os.environ['STUB_NOTIFY_LOG'], 'a').write(json.dumps(sys.argv[1:], ensure_ascii=False) + '\\n')\n")
    py = repo / ".venv" / "bin"
    py.mkdir(parents=True)
    (py / "python").symlink_to(sys.executable)
    return repo, notify_log


def _run_backup(repo: Path, tmp_path: Path, upload_rc: str, verify_rc: str):
    env = dict(os.environ)
    env.update({
        "REPO": str(repo), "GIT_REPO": str(ROOT),
        "STUB_UPLOAD_RC": upload_rc, "STUB_VERIFY_RC": verify_rc,
        "STUB_NOTIFY_LOG": str(tmp_path / "notify.log"),
        "STUB_SUPPRESS_FILE": str(tmp_path / "suppress.txt"),
        "BACKUP_NOTIFY_DRY_RUN": "1",
    })
    return subprocess.run(["bash", str(repo / "scripts" / "backup_db.sh")],
                          env=env, capture_output=True, text=True, timeout=120)


def _notifications(tmp_path: Path):
    p = tmp_path / "notify.log"
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()] if p.exists() else []


def test_backup_db_single_merged_alert_then_escalates(tmp_path):
    repo, _ = _setup_backup_repo(tmp_path)
    r1 = _run_backup(repo, tmp_path, "1", "1")
    assert r1.returncode == 0, r1.stderr + r1.stdout     # 本地热备成功 → rc 不因上传/演练失败变 1
    notes = _notifications(tmp_path)
    assert len(notes) == 1, notes
    argv = notes[0]
    assert "--tier" in argv and "warning" in argv
    assert any("连续1轮" in a for a in argv)
    body = " ".join(argv)
    assert "本地热备已完成(RC=0)" in body
    assert "R2 上传失败/降级(rc=1)" in body
    assert "恢复演练未通过(rc=1" in body
    assert "--dedup-key" in argv and "backup_chain_failure" in argv
    assert (tmp_path / "suppress.txt").read_text() == "1"   # verify 自告警被抑制

    r2 = _run_backup(repo, tmp_path, "1", "1")
    assert r2.returncode == 0
    notes = _notifications(tmp_path)
    assert len(notes) == 2, notes
    argv2 = notes[1]
    assert "--severe" in argv2
    assert any("连续2轮" in a for a in argv2)
    assert "backup_chain_failure_severe" in argv2

    # 第三轮成功: 零新增告警 + 连败清零
    r3 = _run_backup(repo, tmp_path, "0", "0")
    assert r3.returncode == 0
    assert len(_notifications(tmp_path)) == 2
    streak = json.loads((repo / "data" / "logs" / ".backup_alert_streak.json").read_text())
    assert streak["consecutive_failures"] == 0
