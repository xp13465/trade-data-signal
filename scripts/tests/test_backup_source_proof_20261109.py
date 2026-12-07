"""Real temporary SQLite + filesystem S3 substitute; no production IO/notifications."""
import datetime
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import backup_source_proof as proof
import upload_r2 as ur


# This same transport runs in-process for the actual uploader and in fresh CLI
# processes for verify_backup.sh. Only temporary local objects are accessible.
TRANSPORT = '''import os, json, hashlib
from pathlib import Path
BACKUP_BUCKET = "test-private-backups"
def s3_request(method, key, payload=b"", bucket=None, with_headers=False, extra_headers=None, **kw):
    assert bucket == BACKUP_BUCKET
    if os.environ.get("FIXTURE_READ_ONLY") == "1":
        assert method in ("GET", "HEAD"), "verifier must never upload/mutate backups"
    root = Path(os.environ["FIXTURE_S3"])
    obj = root / key
    meta = Path(str(obj) + ".headers.json")
    if method == "PUT" and (extra_headers or {}).get("x-amz-copy-source"):
        # S3 CopyObject 语义(2026-11-29 返修复刻): public_fund 先传稳定 staging key,
        # 再同桶复制到当日日备份 key。拷字节; 元数据默认 COPY(取源对象),
        # metadata-directive=REPLACE 时用本请求的 x-amz-meta-*(S5: 与 FakeMultipartServer 统一)。
        low = {k.lower(): v for k, v in (extra_headers or {}).items()}
        src = low["x-amz-copy-source"].lstrip("/").split("/", 1)
        assert src[0] == BACKUP_BUCKET
        src_obj = root / src[1]
        if not src_obj.exists():
            result = 404, b"<Error>NoSuchKey</Error>", {}
        else:
            data = src_obj.read_bytes()
            obj.parent.mkdir(parents=True, exist_ok=True)
            obj.write_bytes(data)
            if low.get("x-amz-metadata-directive") == "REPLACE":
                headers = {k: v for k, v in low.items() if k.startswith("x-amz-meta-")}
                headers.update({"Content-Length": str(len(data)),
                                "ETag": hashlib.sha256(data).hexdigest()})
            else:
                headers = json.loads(Path(str(src_obj) + ".headers.json").read_text())
            meta.write_text(json.dumps(headers))
            result = 200, b"<CopyObjectResult/>", {}
    elif method == "PUT":
        obj.parent.mkdir(parents=True, exist_ok=True)
        obj.write_bytes(payload)
        headers = dict(extra_headers or {})
        headers.update({"Content-Length": str(len(payload)), "ETag": hashlib.sha256(payload).hexdigest()})
        meta.write_text(json.dumps(headers))
        result = 200, b"", headers
    elif not obj.exists():
        result = 404, b"", {}
    elif method == "HEAD":
        result = 200, b"", json.loads(meta.read_text())
    elif method == "GET":
        data = obj.read_bytes()
        if extra_headers and "range" in extra_headers:
            start, end = map(int, extra_headers["range"].split("=")[1].split("-"))
            result = 206, data[start:end+1], {}
        else:
            result = 200, data, {}
    else:
        raise AssertionError("unexpected local S3 operation " + method)
    return result if with_headers else result[:2]
'''


def mkdb(path, name, signal_rows=150):
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as c:
        for table in proof.TABLES[name]:
            c.execute(f'CREATE TABLE "{table}" (id INTEGER PRIMARY KEY, value TEXT)')
            c.executemany(f'INSERT INTO "{table}" VALUES (?, ?)',
                          ((i, "before") for i in range(signal_rows if table == "signal_daily" else 3)))


@pytest.fixture
def case(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    for name in proof.TABLES:
        mkdb(repo / "data" / (name + ".db"), name)
    # This fixture replaces conftest's GIT_REPO shim. Fresh real-module imports
    # need their own file, even when no developer .env fallback exists (CI).
    (repo / ".env").write_text(
        "R2_BUCKET=ci-shim-test\n"
        "R2_S3_ENDPOINT=https://invalid.example\n"
        "R2_S3_ACCESS_KEY_ID=ci-shim\n"
        "R2_S3_SECRET_ACCESS_KEY=ci-shim\n")
    (repo / "scripts/lib").mkdir(parents=True)
    (repo / "docs/scripts").mkdir(parents=True)
    (repo / ".venv/bin").mkdir(parents=True)
    (repo / ".venv/bin/python").symlink_to(sys.executable)
    # #384 批4: backup_source_proof.py 依赖同目录 pick_repo.py, 替身 layout 必须同带。
    for file in ["backup_source_proof.py", "pick_repo.py", "verify_backup.sh", "lib/repo_paths.sh"]:
        shutil.copyfile(ROOT / "scripts" / file, repo / "scripts" / file)
    shutil.copyfile(ROOT / "docs/scripts/restore_r2_db_backup.py", repo / "docs/scripts/restore_r2_db_backup.py")
    (repo / "scripts/upload_r2.py").write_text(TRANSPORT)
    (repo / "scripts/notify.py").write_text('import os,sys\nfrom pathlib import Path\nPath(os.environ["FIXTURE_NOTIFY"]).write_text("\\n".join(sys.argv))\n')
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in {
        "sleep": "#!/bin/sh\nexit 0\n",
        "date": '#!/bin/sh\nif [ "$1" = "+%u" ]; then echo "${FIXTURE_DOW:-1}"; else /bin/date "$@"; fi\n',
        "df": '#!/bin/sh\necho "Filesystem 1024-blocks Used Available Capacity Mounted"\necho "/fixture 99999999 0 99999999 0% /"\n',
    }.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    env = {"REPO": str(repo), "GIT_REPO": str(repo), "MAIN_REPO": str(repo),
           "FIXTURE_S3": str(tmp_path / "s3"),
           "FIXTURE_NOTIFY": str(tmp_path / "notify"), "VERIFY_NOTIFY_DRY_RUN": "1",
           "R2_DB_BACKUP_PROOF": str(repo / "data/logs/run-source.json"),
           "R2_DB_BACKUP_RUN_ID": "fixture-run-a", "VERIFY_PUBLIC_FUND": "1",
           "R2_DB_BACKUP_REQUIRE_PUBLIC_FUND": "1",
           "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"]}
    env.update(VERIFY_BACKUP_SOURCE_PROOF=env["R2_DB_BACKUP_PROOF"], VERIFY_BACKUP_RUN_ID=env["R2_DB_BACKUP_RUN_ID"])
    for key, val in env.items():
        monkeypatch.setenv(key, val)
    module = type(sys)("fixture_transport")
    exec(TRANSPORT, module.__dict__)
    monkeypatch.setattr(ur, "BACKUP_BUCKET", module.BACKUP_BUCKET)
    monkeypatch.setattr(ur, "s3_request", module.s3_request)
    monkeypatch.setattr(ur, "s3_head", lambda key, **kw: (200, "fixture", str((tmp_path / "s3" / key).stat().st_size)))
    for method in ["_maybe_upload_weekly", "_maybe_upload_monthly", "_maybe_upload_weekly_file",
                   "_maybe_upload_monthly_file", "_prune_r2_backup"]:
        monkeypatch.setattr(ur, method, lambda *a, **kw: None)
    return repo, tmp_path


def upload(case):
    ur.cmd_upload_db()
    return json.loads(Path(os.environ["R2_DB_BACKUP_PROOF"]).read_text())


def verify(case, **env):
    repo, _ = case
    return subprocess.run(["bash", str(repo / "scripts/verify_backup.sh")],
                          env={**os.environ, "FIXTURE_READ_ONLY": "1", **env}, text=True, capture_output=True, timeout=25)


def test_real_upload_restore_and_live_minus_116(case):
    receipt = upload(case)
    assert receipt["complete"] and set(receipt["objects"]) == set(proof.TABLES)
    receipt_path = Path(os.environ["R2_DB_BACKUP_PROOF"])
    assert receipt_path.stat().st_size < 16 << 10
    assert receipt_path.stat().st_mode & 0o777 == 0o600
    with sqlite3.connect(case[0] / "data/sentiment.db") as c:
        c.execute("DELETE FROM signal_daily WHERE id < 116")
    r = verify(case)
    assert r.returncode == 0, r.stdout + r.stderr
    assert '"delta": -116' in r.stdout and 'live_drift=-116' in r.stdout
    assert not (case[1] / "notify").exists()


def test_real_restore_emits_source_bound_ops_indices(case, monkeypatch):
    repo, _ = case
    # #384 批4: 这些证据脚本依赖同目录 pick_repo.py, 替身 layout 必须同带。
    for file in ('ops_business_evidence.py','delivery_evidence.py','ops_monitor.py','pick_repo.py','fx_contract_assert.py'):
        shutil.copyfile(ROOT/'scripts'/file,repo/'scripts'/file)
    monkeypatch.setenv('OPS_DELIVERY_EVIDENCE_ENABLED','1')
    monkeypatch.setenv('INVOCATION_ID','a'*32)
    receipt=upload(case)
    result=verify(case)
    assert result.returncode==0,result.stdout+result.stderr
    for name in proof.TABLES:
        index=json.loads((repo/'data/ops_delivery/index'/('backup-'+name+'.json')).read_text())
        assert index['stage_status']=='success'
        assert index['attempt_id']==receipt['run_id']
        assert index['consumer_witness']['invocation_id']=='a'*32
        assert index['outputs'][0]['sha256']==receipt['objects'][name]['raw']['sha256']
        assert index['counts']['expected']==index['counts']['validated']==len(proof.TABLES[name])
        # No reviewed loaded-code identity was provisioned by this isolated fixture.
        assert index['code_identity']['sha']=='unknown'
    assert not (case[1]/'notify').exists()


@pytest.mark.parametrize("attack", ["truncate", "wrong-object", "same-length", "covered-run", "receipt-tamper", "wrong-run", "no-proof"])
def test_object_and_proof_attacks_fail(case, attack):
    receipt = upload(case)
    entry = receipt["objects"]["sentiment"]
    obj = case[1] / "s3" / entry["key"]
    overrides = {}
    if attack == "truncate":
        obj.write_bytes(obj.read_bytes()[:-10])
    elif attack == "wrong-object":
        obj.write_bytes((case[1] / "s3" / receipt["objects"]["stock_daily"]["key"]).read_bytes())
    elif attack == "same-length":
        data = bytearray(obj.read_bytes()); data[len(data)//2] ^= 1; obj.write_bytes(data)
    elif attack == "covered-run":
        headers = Path(str(obj) + ".headers.json")
        h = json.loads(headers.read_text()); h["x-amz-meta-backup-run-id"] = "fixture-run-b"
        headers.write_text(json.dumps(h))  # even identical bytes/length cannot impersonate this run
    elif attack == "receipt-tamper":
        entry["tables"]["signal_daily"] += 1
        proof.atomic_json(os.environ["R2_DB_BACKUP_PROOF"], receipt)
    elif attack == "wrong-run":
        overrides["VERIFY_BACKUP_RUN_ID"] = "wrong-run"
    else:
        Path(os.environ["R2_DB_BACKUP_PROOF"]).unlink()
    r = verify(case, **overrides)
    assert r.returncode == 1, r.stdout + r.stderr
    assert (case[1] / "notify").exists()


@pytest.mark.parametrize("damage", ["empty", "missing", "corrupt"])
def test_matching_source_cannot_hide_bad_backup(case, damage):
    src = case[0] / "data/sentiment.db"
    if damage == "corrupt":
        src.write_bytes(b"not SQLite")
        with pytest.raises(SystemExit) as error:
            upload(case)
        assert error.value.code == 1
        receipt = json.loads(Path(os.environ["R2_DB_BACKUP_PROOF"]).read_text())
        assert not receipt["complete"] and "sentiment" not in receipt["objects"]
        return
    with sqlite3.connect(src) as c:
        c.execute("DELETE FROM signal_daily" if damage == "empty" else "DROP TABLE signal_daily")
    upload(case)
    assert verify(case).returncode == 1


@pytest.mark.parametrize("damage", ["empty-live", "missing-live", "other-table-drop"])
def test_real_live_failures_still_alert(case, damage):
    upload(case)
    with sqlite3.connect(case[0] / "data/sentiment.db") as c:
        c.execute({"empty-live": "DELETE FROM signal_daily", "missing-live": "DROP TABLE signal_daily",
                   "other-table-drop": "DELETE FROM daily_metric WHERE id=0"}[damage])
    r = verify(case)
    assert r.returncode == 1 and (case[1] / "notify").exists()


def test_non_sunday_skip_healthy(case):
    upload(case)
    r = verify(case, VERIFY_PUBLIC_FUND="auto", FIXTURE_DOW="1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "SKIP(周频未到:非周日)" in r.stdout


def test_wal_commits_and_live_writes_during_upload(case, monkeypatch):
    src = sqlite3.connect(case[0] / "data/sentiment.db")
    src.execute("PRAGMA journal_mode=WAL")
    src.execute("PRAGMA wal_autocheckpoint=0")
    src.execute("INSERT INTO signal_daily VALUES (9999, 'in WAL')")
    src.commit()
    real_put = ur.s3_request
    def write_after_capture(method, key, *a, **kw):
        if method == "PUT" and "sentiment_" in key:
            src.execute("DELETE FROM signal_daily WHERE id < 116"); src.commit()
        return real_put(method, key, *a, **kw)
    monkeypatch.setattr(ur, "s3_request", write_after_capture)
    try:
        rec = upload(case)
        assert rec["objects"]["sentiment"]["tables"]["signal_daily"] == 151
        r = verify(case)
        assert r.returncode == 0 and '"delta": -116' in r.stdout, r.stdout + r.stderr
    finally:
        src.close()


@pytest.mark.parametrize("rows,live", [(72108,71992), (72139,72032), (72171,72058)])
def test_unbound_historical_counts_never_turn_green(case, rows, live):
    # Execute the actual checker against physical DB files without a source marker.
    repo, tmp = case
    bdb = tmp / ("sentiment_" + datetime.date.today().strftime("%Y%m%d") + ".db")
    mkdb(bdb, "sentiment", rows)
    with sqlite3.connect(repo / "data/sentiment.db") as c:
        c.execute("DELETE FROM signal_daily")
        c.executemany("INSERT INTO signal_daily VALUES (?, 'live')", ((i,) for i in range(live)))
    script = (ROOT / "scripts/verify_backup.sh").read_text()
    block = script.split("VERIFY_REPORT=$(", 1)[1].split("<<'PYEOF'\n", 1)[1].split("\nPYEOF", 1)[0]
    r = subprocess.run([sys.executable, "-", str(bdb), "", "", "", "", str(repo / "data"), "public_fund=SKIP(周频未到:非周日)"],
                       input=block, text=True, capture_output=True, timeout=15)
    assert "VERIFY_OK=0" in r.stdout and "unknown/not_verified" in r.stdout


def test_public_fund_bound_drill_does_not_trust_skip_ledger(case):
    upload(case)
    # Source stat is unchanged and HEAD length matches, but the new drill still
    # uploads a new owned snapshot so an old ledger cannot fabricate this run.
    os.environ["R2_DB_BACKUP_RUN_ID"] = "fixture-run-b"
    os.environ["VERIFY_BACKUP_RUN_ID"] = "fixture-run-b"
    rec = upload(case)
    assert rec["objects"]["public_fund"]["run_id"] == "fixture-run-b"
    assert verify(case).returncode == 0


def test_file_multipart_metadata_reaches_initiate(case, monkeypatch):
    calls = []
    parts = {}
    def transport(method, key, payload=b"", query="", with_headers=False, **kw):
        calls.append((method, query, kw.get("extra_headers")))
        if query == "uploads=":
            return 200, b"<UploadId>fixture</UploadId>"
        if method == "PUT":
            parts[query] = payload
            return 200, b"", {"ETag": "part"}
        return 200, b"<CompleteMultipartUploadResult/>"
    monkeypatch.setattr(ur, "s3_request", transport)
    monkeypatch.setattr(ur, "_MULTIPART_THRESHOLD", 1)
    f = case[1] / "parts"; f.write_bytes(b"source-bytes")
    meta = {"x-amz-meta-backup-run-id": "test"}
    assert ur._upload_file_to_key("backup/test", f, "application/gzip", bucket=ur.BACKUP_BUCKET, extra_headers=meta)[0] == 200
    assert calls[0] == ("POST", "uploads=", meta)
    assert b"".join(parts.values()) == f.read_bytes()


def test_same_key_uploaded_by_another_run_cannot_revalidate_old_receipt(case, monkeypatch):
    old = upload(case)
    old_path = case[1] / "old-source.json"
    proof.atomic_json(old_path, old)
    monkeypatch.setenv("R2_DB_BACKUP_RUN_ID", "fixture-run-b")
    upload(case)  # a real successful overwrite through the actual uploader
    r = verify(case, VERIFY_BACKUP_SOURCE_PROOF=str(old_path), VERIFY_BACKUP_RUN_ID="fixture-run-a")
    assert r.returncode == 1 and (case[1] / "notify").exists()


def test_incomplete_upload_receipt_cannot_reuse_old_success(case, monkeypatch):
    upload(case)
    real = ur.s3_request
    def fail_stock(method, key, *a, **kw):
        if method == "PUT" and "stock_daily_" in key:
            return 500, b"fixture failure"
        return real(method, key, *a, **kw)
    monkeypatch.setattr(ur, "s3_request", fail_stock)
    with pytest.raises(SystemExit):
        upload(case)
    receipt = json.loads(Path(os.environ["R2_DB_BACKUP_PROOF"]).read_text())
    assert receipt["complete"] is False and "stock_daily" not in receipt["objects"]
    assert verify(case).returncode == 1


@pytest.mark.parametrize("local_bad,upload_rc,verify_rc", [(False,0,1), (False,1,0), (True,0,0)])
def test_parent_local_rc_stays_separate(case, monkeypatch, local_bad, upload_rc, verify_rc):
    repo, _ = case
    shutil.copyfile(ROOT / "scripts/backup_db.sh", repo / "scripts/backup_db.sh")
    if local_bad:
        (repo / "data/sentiment.db").write_bytes(b"corrupt fixture")
    (repo / "scripts/upload_r2.py").write_text(
        "import os,sys\nassert os.environ['R2_DB_BACKUP_RUN_ID']\n"
        "assert os.environ['R2_DB_BACKUP_PROOF']\nsys.exit(" + str(upload_rc) + ")\n")
    (repo / "scripts/verify_backup.sh").write_text(
        '#!/bin/sh\ntest -n "$VERIFY_BACKUP_RUN_ID" || exit 90\n'
        'test -n "$VERIFY_BACKUP_SOURCE_PROOF" || exit 91\nexit ' + str(verify_rc) + '\n')
    r = subprocess.run(["bash", str(repo / "scripts/backup_db.sh")],
                       text=True, capture_output=True, timeout=20)
    assert r.returncode == int(local_bad), r.stdout + r.stderr
    assert f"local_rc={int(local_bad)} upload_rc={upload_rc} verify_rc={verify_rc}" in r.stdout


def test_same_size_valid_sqlite_content_change_is_detected(case):
    src = case[0] / "data/sentiment.db"
    entry = {"name": "sentiment"}
    gz = case[1] / "capture.gz"
    ur._sqlite_snapshot_to_gz(src, gz, source=entry)
    import gzip
    restored = case[1] / "restored.db"
    restored.write_bytes(gzip.decompress(gz.read_bytes()))
    before = restored.stat().st_size
    with sqlite3.connect(restored) as c:
        c.execute("UPDATE signal_daily SET value='after!' WHERE id=0")
    assert restored.stat().st_size == before
    assert proof.snapshot_counts(restored, "sentiment") == entry["tables"]
    with pytest.raises(ValueError, match="fingerprint"):
        proof.check_restored(restored, entry)


def test_object_changes_during_range_download_fails_without_success_marker(case):
    rec = upload(case)
    entry = rec["objects"]["sentiment"]
    def downloaded_then_overwritten(key, gz, total, **kw):
        obj = case[1] / "s3" / key
        gz.write_bytes(obj.read_bytes())
        header_path = Path(str(obj) + ".headers.json")
        headers = json.loads(header_path.read_text())
        headers["x-amz-meta-backup-run-id"] = "another-run"
        header_path.write_text(json.dumps(headers))
    out = case[1] / "range-race"
    with pytest.raises(ValueError, match="metadata mismatch"):
        proof.restore_bound(ur, os.environ["R2_DB_BACKUP_PROOF"], rec["run_id"], "sentiment", out, downloaded_then_overwritten)
    assert not list(out.glob("*.source-verified.json"))


def test_real_small_sample_stream_and_disk_peak(case, monkeypatch):
    import tempfile
    src = case[0] / "data/sentiment.db"
    with sqlite3.connect(src) as c:
        c.executemany("UPDATE signal_daily SET value=? WHERE id=?", ((os.urandom(65536), i) for i in range(80)))
    monkeypatch.setattr(tempfile, "tempdir", str(case[1]))
    gz = case[1] / "sample.db.gz"
    peaks = []
    real_fingerprint = proof.fingerprint
    def observe(path):
        if Path(path) == gz:
            raw = next(case[1].glob("r2-db-snapshot-*/snapshot.db"))
            peaks.append({"raw": raw.stat().st_size, "gzip": gz.stat().st_size,
                          "peak_raw_plus_gzip": raw.stat().st_size + gz.stat().st_size})
        return real_fingerprint(path)
    monkeypatch.setattr(proof, "fingerprint", observe)
    real_copy = shutil.copyfileobj
    chunks = []
    def observe_copy(fin, fout, length):
        chunks.append(length)
        return real_copy(fin, fout, length)
    monkeypatch.setattr(shutil, "copyfileobj", observe_copy)
    # The capture path must not materialize the raw database with read_bytes().
    monkeypatch.setattr(Path, "read_bytes", lambda self: (_ for _ in ()).throw(AssertionError("whole file read")))
    entry = {"name": "sentiment"}
    ur._sqlite_snapshot_to_gz(src, gz, source=entry)
    assert chunks == [4 << 20] and peaks[0]["raw"] > 4 << 20
    assert peaks[0]["peak_raw_plus_gzip"] < entry["raw"]["size"] * 2.01
    assert not list(case[1].glob("r2-db-snapshot-*"))
    # This is a reproducible small-sample observation, not production capacity.
    print("RESOURCE_SAMPLE=" + json.dumps(peaks[0], sort_keys=True))


def test_small_snapshot_space_low_uses_serialize_and_still_uploads(case, monkeypatch):
    """MUST-2(2026-11-29 返修): 临时空间不足 + 小库(<= 内存上限) ⇒ SQLite serialize() 全内存
    快照继续上传, 不再「空间门一律阻止上传」。public_fund 大库预检仍按空间降级(生产 790MB
    超过内存上限, 不可能整库进内存)。"""
    import gzip as _gzip
    original = shutil.disk_usage
    monkeypatch.setattr(shutil, "disk_usage", lambda p: original(p)._replace(free=1))
    # 全内存快照路径不得退化成 read_bytes() 整读(与 test_real_small_sample_stream_and_disk_peak 同纪律)
    monkeypatch.setattr(Path, "read_bytes", lambda self: (_ for _ in ()).throw(AssertionError("whole file read")))
    calls = []
    def fake_s3(method, key, payload=b"", **kw):
        calls.append({"method": method, "key": key, "payload": payload})
        return 200, b"<CopyObjectResult/>"
    monkeypatch.setattr(ur, "s3_request", fake_s3)
    with pytest.raises(SystemExit) as error:
        upload(case)
    assert error.value.code == 1   # public_fund 空间降级 ⇒ 非零退出
    receipt = json.loads(Path(os.environ["R2_DB_BACKUP_PROOF"]).read_text())
    assert receipt["complete"] is False
    assert set(receipt["objects"]) == set(proof.TABLES) - {"public_fund"}
    assert [d["name"] for d in receipt["degraded"]] == ["public_fund"]
    puts = [c for c in calls if c["method"] == "PUT" and c["key"].startswith("backup/")]
    assert len(puts) == len(proof.TABLES) - 1
    for call in puts:
        assert _gzip.decompress(call["payload"]).startswith(b"SQLite format 3\x00")


def test_small_snapshot_space_low_beyond_memory_cap_prevents_upload(case, monkeypatch):
    """命中内存上限(>512MiB 等价)时, 空间门仍应阻止上传并降级 —— 旧「阻止上传」契约只保留在这里。"""
    original = shutil.disk_usage
    monkeypatch.setattr(shutil, "disk_usage", lambda p: original(p)._replace(free=1))
    monkeypatch.setattr(ur, "_SMALL_DB_INMEMORY_MAX", 1)
    calls = []
    monkeypatch.setattr(ur, "s3_request", lambda *a, **kw: calls.append((a, kw)))
    # 2026-12-07 起 upload(cmd_upload_db) 备份收尾自动清 protected-versions overfit
    # 旧版(会发列举 GET)。本用例聚焦「空间降级零外发」, 关掉自动清理保持原断言语义
    # (prune 行为另有 test_r2_prune_overfit_staging_20261207 专项覆盖)。
    monkeypatch.setenv("R2_PROTECTED_PRUNE_DISABLE", "1")
    with pytest.raises(SystemExit) as error:
        upload(case)
    assert error.value.code == 1
    assert calls == []
    assert not json.loads(Path(os.environ["R2_DB_BACKUP_PROOF"]).read_text())["complete"]


def test_restore_space_gate_prevents_range_allocation_and_preserves_history(case, monkeypatch):
    rec = upload(case)
    old_file = case[1] / "old-history.db"
    old_file.write_bytes(b"history must not be cleaned")
    original = shutil.disk_usage
    monkeypatch.setattr(shutil, "disk_usage", lambda p: original(p)._replace(free=1))
    def forbidden(*a, **kw):
        raise AssertionError("download must not start with insufficient space")
    out = case[1] / "no-space"
    with pytest.raises(OSError, match="insufficient temporary space"):
        proof.restore_bound(ur, os.environ["R2_DB_BACKUP_PROOF"], rec["run_id"], "sentiment", out, forbidden)
    assert old_file.read_bytes() == b"history must not be cleaned"
    assert not list(out.iterdir())


@pytest.mark.parametrize("dow,mode,skip,expected", [(1,"auto","0","0"), (7,"auto","0","1"), (1,"1","0","1"), (7,"0","0","0"), (7,"auto","1","0")])
def test_only_existing_parent_schedule_requests_fresh_pf(case, monkeypatch, dow, mode, skip, expected):
    repo, _ = case
    shutil.copyfile(ROOT / "scripts/backup_db.sh", repo / "scripts/backup_db.sh")
    (repo / "scripts/upload_r2.py").write_text("import os\nassert os.environ['R2_DB_BACKUP_REQUIRE_PUBLIC_FUND'] == " + repr(expected) + "\n")
    (repo / "scripts/verify_backup.sh").write_text("#!/bin/sh\nexit 0\n")
    monkeypatch.setenv("FIXTURE_DOW", str(dow))
    monkeypatch.setenv("VERIFY_PUBLIC_FUND", mode)
    monkeypatch.setenv("VERIFY_BACKUP_SKIP", skip)
    r = subprocess.run(["bash", str(repo / "scripts/backup_db.sh")], text=True, capture_output=True, timeout=20)
    assert r.returncode == 0 and "R2 上传失败" not in r.stdout, r.stdout + r.stderr



def restore_entry(case, name):
    """Exercise the actual existing Range implementation for one receipt entry."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("p2_range_restore", ROOT / "docs/scripts/restore_r2_db_backup.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.ur = ur
    return proof.restore_bound(ur, os.environ["R2_DB_BACKUP_PROOF"], os.environ["R2_DB_BACKUP_RUN_ID"],
                               name, case[1] / ("restored-" + name), module.download)


@pytest.mark.parametrize("bad", list(proof.TABLES))
def test_bad_database_does_not_cancel_healthy_upload_or_verification(case, bad):
    (case[0] / "scripts/notify.py").write_text(
        "import os\nwith open(os.environ['FIXTURE_NOTIFY'], 'a') as f: f.write('called\\n')\n")
    (case[0] / "data" / (bad + ".db")).write_bytes(b"corrupt SQLite fixture")
    with pytest.raises(SystemExit) as error:
        upload(case)
    assert error.value.code == 1
    receipt = json.loads(Path(os.environ["R2_DB_BACKUP_PROOF"]).read_text())
    healthy = set(proof.TABLES) - {bad}
    assert receipt["complete"] is False and set(receipt["objects"]) == healthy
    assert len(list((case[1] / "s3/backup").glob("*.db.gz"))) == len(proof.TABLES) - 1
    for name in healthy:
        restored = restore_entry(case, name)
        entry = proof.verified_entry(restored, os.environ["R2_DB_BACKUP_PROOF"], receipt["run_id"], name, ur.BACKUP_BUCKET)
        assert entry == receipt["objects"][name]
    with pytest.raises(KeyError):
        restore_entry(case, bad)
    r = verify(case)
    assert r.returncode == 1 and "VERIFY_OK=0" in r.stdout, r.stdout + r.stderr
    assert "receipt.complete=false" in r.stdout
    for name in healthy:
        assert f"{name}: run={receipt['run_id']} source identity + SHA256 + counts [OK]" in r.stdout
    assert (case[1] / "notify").read_text() == "called\n"


def test_incomplete_run_with_all_successful_entries_still_fails_overall(case):
    receipt = upload(case)
    receipt["complete"] = False  # e.g. final completion write never committed
    proof.atomic_json(os.environ["R2_DB_BACKUP_PROOF"], receipt)
    r = verify(case)
    assert r.returncode == 1 and "VERIFY_OK=0" in r.stdout, r.stdout + r.stderr
    assert "receipt.complete=false" in r.stdout
    assert r.stdout.count("source identity + SHA256 + counts [OK]") == len(proof.TABLES)


def test_failed_new_run_never_reuses_the_bad_databases_old_object(case, monkeypatch):
    old = upload(case)
    obj = case[1] / "s3" / old["objects"]["sentiment"]["key"]
    old_bytes = obj.read_bytes()
    monkeypatch.setenv("R2_DB_BACKUP_RUN_ID", "fixture-run-b")
    monkeypatch.setenv("VERIFY_BACKUP_RUN_ID", "fixture-run-b")
    (case[0] / "data/sentiment.db").write_bytes(b"corrupt fixture")
    with pytest.raises(SystemExit) as error:
        upload(case)
    assert error.value.code == 1 and obj.read_bytes() == old_bytes
    receipt = json.loads(Path(os.environ["R2_DB_BACKUP_PROOF"]).read_text())
    assert receipt["complete"] is False and "sentiment" not in receipt["objects"]
    assert all(e["run_id"] == "fixture-run-b" for e in receipt["objects"].values())
    r = verify(case)
    assert r.returncode == 1 and "sentiment=FAIL" in r.stdout
    assert "sentiment: run=" not in r.stdout
    assert r.stdout.count("source identity + SHA256 + counts [OK]") == len(proof.TABLES) - 1


@pytest.mark.parametrize("stage", ["gzip", "source-integrity", "put"])
def test_per_db_capture_and_upload_errors_do_not_abort_the_next_db(case, monkeypatch, stage):
    original = ur._sqlite_snapshot_to_gz
    real_s3 = ur.s3_request
    def failed_snapshot(src, dst, **kw):
        if Path(src).name == "sentiment.db":
            if stage == "gzip":
                raise OSError("fixture gzip write failure")
            if stage == "source-integrity":
                raise ValueError("fixture source integrity failure")
        return original(src, dst, **kw)
    def failed_put(method, key, *a, **kw):
        if method == "PUT" and "sentiment_" in key:
            raise OSError("fixture upload failure")
        return real_s3(method, key, *a, **kw)
    monkeypatch.setattr(ur, "_sqlite_snapshot_to_gz", failed_snapshot)
    if stage == "put":
        monkeypatch.setattr(ur, "s3_request", failed_put)
    with pytest.raises(SystemExit) as error:
        upload(case)
    assert error.value.code == 1
    receipt = json.loads(Path(os.environ["R2_DB_BACKUP_PROOF"]).read_text())
    assert receipt["complete"] is False
    assert set(receipt["objects"]) == set(proof.TABLES) - {"sentiment"}



def test_bad_database_without_receipt_still_uploads_healthy_targets(case, monkeypatch):
    monkeypatch.delenv("R2_DB_BACKUP_PROOF")
    monkeypatch.delenv("R2_DB_BACKUP_RUN_ID")
    (case[0] / "data/sentiment.db").write_bytes(b"corrupt SQLite fixture")
    with pytest.raises(SystemExit) as error:
        upload(case)
    assert error.value.code == 1
    objects = [p.name for p in (case[1] / "s3/backup").glob("*.db.gz")]
    assert len(objects) == len(proof.TABLES) - 1 and not any("sentiment_" in p for p in objects)
    assert not Path(os.environ["VERIFY_BACKUP_SOURCE_PROOF"]).exists()



@pytest.mark.parametrize("bad", ["sentiment", "public_fund"])
def test_real_http_response_truncation_is_isolated_in_both_upload_channels(case, monkeypatch, bad):
    import http.client
    import importlib.util
    import io
    spec = importlib.util.spec_from_file_location("r2_actual_s3_wire", ROOT / "scripts/upload_r2.py")
    wire = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wire)
    monkeypatch.setattr(wire, "_route_bucket", lambda bucket: ("fixture.invalid", "fake-ak", "fake-sk"))
    monkeypatch.setattr(wire, "_work_sleep", lambda seconds: None)
    attempts = []
    exhausted = []
    class LocalSocket:
        def makefile(self, *a, **kw):
            return io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\nConnection: close\r\n\r\n")
    class Connection:
        def __init__(self, *a, **kw): pass
        def request(self, method, uri, body=None, headers=None):
            attempts.append((method, uri))
        def getresponse(self):
            response = http.client.HTTPResponse(LocalSocket())
            response.begin()
            return response
        def close(self): pass
    monkeypatch.setattr(wire.http.client, "HTTPSConnection", Connection)
    local_transport = ur.s3_request
    # public_fund 的真实数据通道 2026-11-29 起是稳定 staging key(日 key 由服务端复制产生),
    # 所以「该库上传被截断」要打 staging key; 打日 key 只会截到复制/回退, 已不是同一语义。
    bad_prefix = "backup_db/public_fund" if bad == "public_fund" else f"backup/{bad}_"
    def truncated_target(method, key, *a, **kw):
        if method == "PUT" and key.startswith(bad_prefix):
            try:
                return wire.s3_request(method, key, *a, **kw)
            except http.client.IncompleteRead as exc:
                exhausted.append(type(exc))
                raise
        return local_transport(method, key, *a, **kw)
    monkeypatch.setattr(ur, "s3_request", truncated_target)
    with pytest.raises(SystemExit) as error:
        upload(case)
    assert error.value.code == 1
    # S2(2026-11-29): 单分片走 s3_request 有界重试 5 次, 精确次数是「重试有界」的守卫,
    # 不是可放宽的细节; 末次仍 IncompleteRead 才抛出。
    assert len(attempts) == 5, attempts
    assert exhausted and exhausted[-1] is http.client.IncompleteRead
    assert all(method == "PUT" and f"/{bad_prefix}" in uri for method, uri in attempts)
    receipt = json.loads(Path(os.environ["R2_DB_BACKUP_PROOF"]).read_text())
    healthy = set(proof.TABLES) - {bad}
    assert receipt["complete"] is False and set(receipt["objects"]) == healthy
    assert len(list((case[1] / "s3/backup").glob("*.db.gz"))) == len(proof.TABLES) - 1
    for name in healthy:
        restored = restore_entry(case, name)
        assert proof.verified_entry(restored, os.environ["R2_DB_BACKUP_PROOF"], receipt["run_id"], name,
                                    ur.BACKUP_BUCKET) == receipt["objects"][name]
    r = verify(case)
    assert r.returncode == 1 and "receipt.complete=false" in r.stdout, r.stdout+r.stderr
    assert r.stdout.count("source identity + SHA256 + counts [OK]") == len(proof.TABLES) - 1
