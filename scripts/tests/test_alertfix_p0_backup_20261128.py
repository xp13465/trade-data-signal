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

import datetime
import gzip
import hashlib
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
import backup_source_proof as bsp  # noqa: E402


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


class FakeMultipartServer:
    """真实形态的 multipart 服务端替身(零网络): upload_id 绑定创建时的 key(同 R2/S3)。

    2026-11-29 返修 BLOCK-1: 旧 FakeMultipart 只按 partNumber 记分片、无视 key, 掩盖了
    「日轮换 key 让隔夜 ListParts 必然 404」这一生产事实。本替身跨两次调用保留服务端状态,
    并对 ListParts/upload-part 校验 key 与 upload_id 的绑定; 另可模拟瞬时 ListParts 失败。
    """

    def __init__(self):
        self.calls = []
        self.uploads = {}      # uid -> {"key":..., "bucket":..., "parts": {pn: bytes}, "meta": {...}}
        self.objects = {}      # (bucket, key) -> bytes
        self.meta = {}         # (bucket, key) -> {x-amz-meta-*: value}
        self.fail_parts = set()
        self.head_bad = set()  # (bucket, key): HEAD 故意不回元数据(模拟落地元数据对不上本夜 proof)
        self.list_error = None  # ("status", 503) 或 ("exc", <exception>)
        self.next_uid = 0
        self.lock = threading.Lock()

    @staticmethod
    def _meta_headers(extra_headers):
        return {k.lower(): v for k, v in (extra_headers or {}).items()
                if k.lower().startswith("x-amz-meta-")}

    def __call__(self, method, key, payload=b"", query="", bucket=None, content_type=None,
                 with_headers=False, keep_alive=False, extra_headers=None, progress_label=None):
        self.calls.append({"method": method, "key": key, "query": query, "bucket": bucket,
                           "extra_headers": extra_headers})
        low = {k.lower(): v for k, v in (extra_headers or {}).items()}
        copy_src = low.get("x-amz-copy-source")
        if method == "PUT" and copy_src:
            bkt, _, src_key = copy_src.lstrip("/").partition("/")
            data = self.objects.get((bkt, src_key))
            if data is None:
                return 404, b"<Error><Code>NoSuchKey</Code></Error>"
            self.objects[(bucket, key)] = data
            # S3 CopyObject 语义: 默认 COPY(带源元数据), metadata-directive=REPLACE 时用本请求
            # 的 x-amz-meta-* 覆盖。旧替身只拷字节 ⇒ 掩盖了「续传命中带旧夜元数据」的 B2。
            if low.get("x-amz-metadata-directive") == "REPLACE":
                self.meta[(bucket, key)] = self._meta_headers(extra_headers)
            else:
                self.meta[(bucket, key)] = dict(self.meta.get((bkt, src_key), {}))
            return 200, b'<CopyObjectResult><ETag>"copy"</ETag></CopyObjectResult>'
        if method == "HEAD":
            data = self.objects.get((bucket, key))
            if data is None:
                return (404, b"", {}) if with_headers else (404, b"")
            headers = {"Content-Length": str(len(data)), "ETag": '"head"'}
            if (bucket, key) not in self.head_bad:
                headers.update(self.meta.get((bucket, key), {}))
            return (200, b"", headers) if with_headers else (200, b"")
        if method == "POST" and query == "uploads=":
            with self.lock:
                self.next_uid += 1
                uid = f"uid-{self.next_uid}"
                self.uploads[uid] = {"key": key, "bucket": bucket, "parts": {},
                                     "meta": self._meta_headers(extra_headers)}
            return 200, (f"<InitiateMultipartUploadResult><UploadId>{uid}</UploadId>"
                         f"</InitiateMultipartUploadResult>").encode()
        if method == "GET" and "uploadId=" in query:
            uid = query.split("uploadId=")[1].split("&")[0]
            if self.list_error:
                kind, val = self.list_error
                if kind == "exc":
                    raise val
                return val, b"<Error><Code>ServiceUnavailable</Code></Error>"
            up = self.uploads.get(uid)
            if up is None or up["key"] != key or up["bucket"] != bucket:
                return 404, b"<Error><Code>NoSuchUpload</Code></Error>"
            body = "".join(f'<Part><PartNumber>{pn}</PartNumber><ETag>"e{pn}"</ETag></Part>'
                           for pn in sorted(up["parts"]))
            return 200, f"<ListPartsResult>{body}</ListPartsResult>".encode()
        if method == "PUT" and "partNumber=" in query:
            pn = int(query.split("partNumber=")[1].split("&")[0])
            uid = query.split("uploadId=")[1].split("&")[0]
            up = self.uploads.get(uid)
            if up is None or up["key"] != key:
                return 404, b"<Error><Code>NoSuchUpload</Code></Error>"
            if pn in self.fail_parts:
                raise ssl.SSLEOFError(8, "EOF occurred in violation of protocol")
            with self.lock:
                up["parts"][pn] = payload
            return 200, b"", {"ETag": f'"e{pn}"'}
        if method == "POST" and "uploadId=" in query:
            uid = query.split("uploadId=")[1].split("&")[0]
            up = self.uploads.pop(uid, None)
            if up is None or up["key"] != key:
                return 404, b"<Error><Code>NoSuchUpload</Code></Error>"
            self.objects[(up["bucket"], key)] = b"".join(
                up["parts"][pn] for pn in sorted(up["parts"]))
            # multipart 用户元数据只在 Create 时定: 续传复用旧 upload_id ⇒ 这里落地的是旧夜
            # 元数据(生产事实), 正是日 key 必须 REPLACE 的理由。
            self.meta[(up["bucket"], key)] = dict(up.get("meta") or {})
            return 200, b"<CompleteMultipartUploadResult/>"
        if method == "DELETE":
            uid = query.split("uploadId=")[1].split("&")[0] if "uploadId=" in query else ""
            self.uploads.pop(uid, None)
            return 204, b""
        if method == "PUT":
            self.objects[(bucket, key)] = payload
            self.meta[(bucket, key)] = self._meta_headers(extra_headers)
            return 200, b""
        raise AssertionError(f"未预期请求 {method} {key} {query}")

    def part_puts(self):
        out = []
        for c in self.calls:
            if c["method"] == "PUT" and "partNumber=" in c["query"]:
                pn = int(c["query"].split("partNumber=")[1].split("&")[0])
                out.append((c["key"], pn))
        return out

    def deletes(self):
        return [c for c in self.calls if c["method"] == "DELETE"]

    def copies(self):
        return [c for c in self.calls if c["method"] == "PUT"
                and (c["extra_headers"] or {}).get("x-amz-copy-source")]

    def head_headers(self, key, bucket=None):
        headers = {}
        if (bucket, key) in self.objects:
            headers["Content-Length"] = str(len(self.objects[(bucket, key)]))
        headers.update(self.meta.get((bucket, key), {}))
        return headers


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


def _stable_upload(tmp_path, monkeypatch, server, identity, key="backup_db/public_fund.db.gz",
                   chain="backup_db/public_fund.db.gz"):
    monkeypatch.setenv("REPO", str(tmp_path))
    src = b"abcdefghijkl"
    return ur._multipart_upload(key, len(src), lambda off, n: src[off:off + n],
                                "application/gzip", bucket="bk",
                                resume_identity=identity, resume_chain=chain)


def _ledger(tmp_path):
    p = tmp_path / "data" / ".r2_multipart_resume.json"
    return json.loads(p.read_text()) if p.exists() else {}


def test_listparts_network_failure_keeps_progress_no_delete(tmp_path, monkeypatch):
    """MUST-1(2026-11-29): ListParts 瞬时网络失败不得 DELETE 旧上传/清台账 —— 保留进度下轮续传。"""
    monkeypatch.setattr(ur, "_MULTIPART_PART_SIZE", 4)
    ident = {"chain": "public_fund", "size": 12, "mtime_ns": 1}
    server = FakeMultipartServer()
    monkeypatch.setattr(ur, "s3_request", server)

    # 第 1 夜: 第 2 片 SSLEOF → 进度落盘(1/3 在)
    server.fail_parts = {2}
    st, _ = _stable_upload(tmp_path, monkeypatch, server, ident)
    assert st in (500, 503)
    entry = _ledger(tmp_path)["bk/backup_db/public_fund.db.gz"]
    uid = entry["upload_id"]
    assert sorted(int(p) for p in entry["parts"]) == [1, 3]

    # 第 2 夜: ListParts 网络 503 → 不 DELETE、台账保留、返回 503
    server.calls.clear()
    server.fail_parts = set()
    server.list_error = ("status", 503)
    st2, data2 = _stable_upload(tmp_path, monkeypatch, server, ident)
    assert st2 == 503 and b"network" in data2, (st2, data2)
    assert server.deletes() == [], server.deletes()
    after = _ledger(tmp_path)
    assert "bk/backup_db/public_fund.db.gz" in after
    assert after["bk/backup_db/public_fund.db.gz"]["upload_id"] == uid
    assert sorted(int(p) for p in after["bk/backup_db/public_fund.db.gz"]["parts"]) == [1, 3]
    assert server.part_puts() == [], "ListParts 失败时不应盲目重传分片"

    # 第 3 夜: 网络恢复(list_error 也是异常形态) → 续传只补第 2 片
    server.list_error = ("exc", ssl.SSLEOFError(8, "EOF"))
    st3, _ = _stable_upload(tmp_path, monkeypatch, server, ident)
    assert st3 == 503 and server.deletes() == []     # 异常形态同样保留
    server.list_error = None
    server.calls.clear()
    st4, _ = _stable_upload(tmp_path, monkeypatch, server, ident)
    assert st4 == 200
    assert [pn for _, pn in server.part_puts()] == [2], server.part_puts()
    assert "bk/backup_db/public_fund.db.gz" not in _ledger(tmp_path)   # 成功清零


def test_listparts_data_error_not_confirmed_absent_keeps_progress(tmp_path, monkeypatch):
    """MUST-1 收口: ListParts 403(非确认不存在)不得 DELETE 进度; 仅 404/NoSuchUpload 才重开。"""
    monkeypatch.setattr(ur, "_MULTIPART_PART_SIZE", 4)
    ident = {"chain": "public_fund", "size": 12, "mtime_ns": 1}
    server = FakeMultipartServer()
    monkeypatch.setattr(ur, "s3_request", server)

    server.fail_parts = {2}
    _stable_upload(tmp_path, monkeypatch, server, ident)
    entry = _ledger(tmp_path)["bk/backup_db/public_fund.db.gz"]
    uid = entry["upload_id"]

    server.calls.clear()
    server.fail_parts = set()
    server.list_error = ("status", 403)   # 权限/签名类: 不是「上传确认不存在」
    st2, data2 = _stable_upload(tmp_path, monkeypatch, server, ident)
    assert st2 == 503 and b"not-confirmed-absent" in data2, (st2, data2)
    assert server.deletes() == [] and server.part_puts() == []
    assert _ledger(tmp_path)["bk/backup_db/public_fund.db.gz"]["upload_id"] == uid

    server.calls.clear()
    server.list_error = ("status", 404)   # 确认不存在 → 允许 DELETE 后重开
    st3, _ = _stable_upload(tmp_path, monkeypatch, server, ident)
    assert st3 == 200
    assert len(server.deletes()) == 1, server.deletes()
    assert sorted(pn for _, pn in server.part_puts()) == [1, 2, 3], server.part_puts()


def test_identity_change_deletes_and_restarts(tmp_path, monkeypatch):
    """源库真变了(身份变) ⇒ 确认不续传: DELETE 旧 upload 并从 0 重传(语义保留)。"""
    monkeypatch.setattr(ur, "_MULTIPART_PART_SIZE", 4)
    server = FakeMultipartServer()
    monkeypatch.setattr(ur, "s3_request", server)
    server.fail_parts = {2}
    _stable_upload(tmp_path, monkeypatch, server, {"chain": "c", "size": 12, "mtime_ns": 1})

    server.calls.clear()
    server.fail_parts = set()
    st, _ = _stable_upload(tmp_path, monkeypatch, server, {"chain": "c", "size": 12, "mtime_ns": 2})
    assert st == 200
    assert len(server.deletes()) == 1, server.deletes()
    assert [pn for _, pn in server.part_puts()] == [1, 2, 3], server.part_puts()


def _make_random_db(path: Path, rows=100):
    """不可压缩内容(随机 hex)的小库: 让 gzip 后仍有多分片, 供 multipart 续传用例。"""
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    con.executemany("INSERT INTO t (v) VALUES (?)",
                    [(os.urandom(64).hex(),) for _ in range(rows)])
    con.commit()
    con.close()
    return path


def test_public_fund_cross_night_resume_new_tmpdir_and_rotating_key(tmp_path, monkeypatch):
    """BLOCK-1(2026-11-29 返修): 走生产路径(_backup_public_fund_db)+ 新 tmpdir + 换日期 key,
    第二晚仍按稳定 staging 链名/源库身份命中续传, 只补缺片, 完成后复制到当日日 key。

    判别力: FakeMultipartServer 对 upload_id 做 key 绑定校验(同 R2); 若上传仍按日轮换 key,
    第二晚 ListParts 必 404 → 全量重传, 本用例会红。
    """
    repo = tmp_path
    data = repo / "data"
    data.mkdir()
    db = _make_random_db(data / "public_fund.db", rows=120)
    monkeypatch.setenv("REPO", str(repo))
    monkeypatch.setenv("R2_PFDB_UPLOAD_RETRY_BACKOFF", "0")   # P0-A: 单测不空等轮间退避
    monkeypatch.setattr(ur, "_MULTIPART_PART_SIZE", 4096)
    monkeypatch.setattr(ur, "_MULTIPART_THRESHOLD", 1)      # 小 gz 也强制走 multipart
    monkeypatch.setattr(ur, "_maybe_upload_weekly_file", lambda *a, **k: None)
    monkeypatch.setattr(ur, "_maybe_upload_monthly_file", lambda *a, **k: None)
    server = FakeMultipartServer()
    monkeypatch.setattr(ur, "s3_request", server)
    chain_key = f"{ur.BACKUP_BUCKET}/{ur._PFDB_STAGING_KEY}"

    # ── 第 1 夜(11-28): 第 2 片 SSLEOF ─────────────────────────────────────
    server.fail_parts = {2}
    ok1 = ur._backup_public_fund_db(data, repo, "20261128")
    assert ok1 is False
    first_puts = server.part_puts()
    assert first_puts and all(k == ur._PFDB_STAGING_KEY for k, _ in first_puts), first_puts
    entry = _ledger(tmp_path)[chain_key]
    assert entry["upload_id"]
    succeeded = {int(pn) for pn in entry["parts"]}
    assert 2 not in succeeded                              # 第 2 片确实失败未落台账
    assert first_puts and max(pn for _, pn in first_puts) >= 3   # 确有多片(否则断言无意义)
    assert server.copies() == []                            # 未完成不复制到日 key

    # ── 第 2 夜(11-29): 新日期 + 新临时目录(生产每晚 mkdtemp), 源库未变 ────
    server.fail_parts = set()
    server.calls.clear()
    ok2 = ur._backup_public_fund_db(data, repo, "20261129")
    assert ok2 is True
    puts2 = server.part_puts()
    assert puts2 and all(k == ur._PFDB_STAGING_KEY for k, _ in puts2), puts2
    assert [pn for _, pn in puts2] == [2], puts2           # 只补第 2 片, 1/3+ 不重传
    assert chain_key not in _ledger(tmp_path)              # 成功后台账清零

    # 完成后服务端复制到当日日备份 key, 内容是完整可解压的 SQLite gz
    copies = server.copies()
    assert len(copies) == 1 and copies[0]["key"] == "backup/public_fund_20261129.db.gz", copies
    assert ur._PFDB_STAGING_KEY in copies[0]["extra_headers"]["x-amz-copy-source"]
    obj = server.objects[(ur.BACKUP_BUCKET, "backup/public_fund_20261129.db.gz")]
    assert gzip.decompress(obj)[:16] == b"SQLite format 3\x00"
    # 源库确实没被改动(身份稳定是续传命中的前提)
    assert db.exists() and db.stat().st_size > 0


# ══════════════════ 1b. B2 返修: gz 确定性 + 日 key 元数据自洽 ══════════════════
def _make_pf_db(path: Path, rows=140):
    """public_fund.db 形态: 5 张 proof 表齐全 + 随机不可压缩内容(gz 必多分片)。"""
    con = sqlite3.connect(path)
    for table in bsp.TABLES["public_fund"]:
        con.execute(f'CREATE TABLE "{table}" (id INTEGER PRIMARY KEY, v TEXT)')
    con.executemany("INSERT INTO fund_daily_nav (v) VALUES (?)",
                    [(os.urandom(64).hex(),) for _ in range(rows)])
    for table in bsp.TABLES["public_fund"]:
        if table != "fund_daily_nav":
            con.execute(f'INSERT INTO "{table}" (v) VALUES (?)', (os.urandom(32).hex(),))
    con.commit()
    con.close()
    return path


def _receipt(run_id):
    return {"schema": 1, "run_id": run_id, "complete": False, "objects": {}}


def _pfdb_env(tmp_path, monkeypatch, server):
    monkeypatch.setenv("REPO", str(tmp_path))
    monkeypatch.setenv("R2_DB_BACKUP_REQUIRE_PUBLIC_FUND", "1")
    # P0-A(2026-12-03): 进程内多轮重试已内建; 单测把轮间退避压到 0, 只验行为不空等。
    monkeypatch.setenv("R2_PFDB_UPLOAD_RETRY_BACKOFF", "0")
    monkeypatch.setattr(ur, "_MULTIPART_PART_SIZE", 4096)
    monkeypatch.setattr(ur, "_MULTIPART_THRESHOLD", 1)
    monkeypatch.setattr(ur, "_maybe_upload_weekly_file", lambda *a, **k: None)
    monkeypatch.setattr(ur, "_maybe_upload_monthly_file", lambda *a, **k: None)
    monkeypatch.setattr(ur, "s3_request", server)


def _assert_day_key_proof_and_restore(tmp_path, server, receipt, run_id, key):
    """日 key 元数据 == 本夜 metadata(entry)、gzip sha == 本夜 source["gzip"];
    再走真实 restore_bound 来源证明链(HEAD 元数据 + 下载指纹 + 解压表计数)端到端复验。"""
    entry = receipt["objects"]["public_fund"]
    assert entry["key"] == key
    headers = server.head_headers(key, ur.BACKUP_BUCKET)
    for k, v in bsp.metadata(entry).items():
        assert headers.get(k) == v, (k, headers)
    assert int(headers["Content-Length"]) == entry["gzip"]["size"]
    obj = server.objects[(ur.BACKUP_BUCKET, key)]
    assert hashlib.sha256(obj).hexdigest() == entry["gzip"]["sha256"]
    receipt["complete"] = True
    proof = tmp_path / "pf-proof.json"
    bsp.atomic_json(proof, receipt)

    def download(k, gz, total, **kw):
        gz.write_bytes(server.objects[(ur.BACKUP_BUCKET, k)])

    restored = bsp.restore_bound(ur, str(proof), run_id, "public_fund",
                                 tmp_path / "restore", download)
    assert bsp.verified_entry(restored, str(proof), run_id, "public_fund",
                              ur.BACKUP_BUCKET) == entry


def test_gzip_generation_deterministic_across_seconds(tmp_path, monkeypatch):
    """B2-1: gzip 头 MTIME 固定 0 —— 同一 raw 跨秒生成逐字节相同(内存 + 落文件两条路径)。

    判别力: 旧实现头 MTIME=当前秒, 本用例把 time.time 拨快 5.5s 后字节必不同 ⇒ 红。
    """
    import time as _time
    raw = os.urandom(200_000)
    monkeypatch.setattr(_time, "time", lambda: 1_000.0)
    a = ur._gzip_bytes(raw)
    monkeypatch.setattr(_time, "time", lambda: 1_005.5)
    b = ur._gzip_bytes(raw)
    assert a == b

    db = _make_random_db(tmp_path / "small.db")
    monkeypatch.setattr(_time, "time", lambda: 1_000.0)
    gz1 = tmp_path / "one.gz"
    ur._sqlite_snapshot_to_gz(db, gz1)
    monkeypatch.setattr(_time, "time", lambda: 1_005.5)
    gz2 = tmp_path / "two.gz"
    ur._sqlite_snapshot_to_gz(db, gz2)
    assert gz1.read_bytes() == gz2.read_bytes()


def test_cross_night_resume_with_receipt_keeps_day_key_proof(tmp_path, monkeypatch):
    """B2-2/B2-3: 带 receipt 的跨夜续传 —— 第 2 晚只补缺片, 日 key 元数据 == 本夜
    metadata(entry)、gzip sha == 本夜指纹, 并通过真实 restore_bound 来源证明链。"""
    data = tmp_path / "data"
    data.mkdir()
    _make_pf_db(data / "public_fund.db")
    server = FakeMultipartServer()
    _pfdb_env(tmp_path, monkeypatch, server)

    # 第 1 晚(11-28): 第 2 片 SSLEOF, 失败轮 receipt 无成功条目
    server.fail_parts = {2}
    r1 = _receipt("run-a")
    assert ur._backup_public_fund_db(data, tmp_path, "20261128", receipt=r1) is False
    assert r1["objects"] == {} and server.copies() == []

    # 第 2 晚(11-29): 源库未变 → 稳定身份续传, 只补第 2 片
    server.fail_parts = set()
    server.calls.clear()
    r2 = _receipt("run-b")
    assert ur._backup_public_fund_db(data, tmp_path, "20261129", receipt=r2) is True
    puts = server.part_puts()
    assert [pn for _, pn in puts] == [2], puts
    assert all(k == ur._PFDB_STAGING_KEY for k, _ in puts)
    copies = server.copies()
    assert len(copies) == 1, copies
    assert copies[0]["extra_headers"]["x-amz-metadata-directive"] == "REPLACE", copies
    _assert_day_key_proof_and_restore(tmp_path, server, r2, "run-b",
                                      "backup/public_fund_20261129.db.gz")


def test_same_night_manual_rerun_resume_keeps_day_key_proof(tmp_path, monkeypatch):
    """B2-3 边界(二审差集「同夜失败后手动重跑」): 同日重跑 + 新 run_id → 续传命中,
    日 key 元数据/字节必须绑定新 run 的 receipt(不能停在失败那轮的旧元数据)。"""
    data = tmp_path / "data"
    data.mkdir()
    _make_pf_db(data / "public_fund.db")
    server = FakeMultipartServer()
    _pfdb_env(tmp_path, monkeypatch, server)

    server.fail_parts = {2}
    assert ur._backup_public_fund_db(data, tmp_path, "20261129", receipt=_receipt("run-a")) is False
    server.fail_parts = set()
    server.calls.clear()
    r2 = _receipt("run-b")
    assert ur._backup_public_fund_db(data, tmp_path, "20261129", receipt=r2) is True
    assert [pn for _, pn in server.part_puts()] == [2]
    _assert_day_key_proof_and_restore(tmp_path, server, r2, "run-b",
                                      "backup/public_fund_20261129.db.gz")


def test_day_key_proof_mismatch_treated_as_upload_failure(tmp_path, monkeypatch):
    """B2-2 回退/失败边界: 复制后或直传后 HEAD 元数据对不上本夜 proof ⇒ 绝不静默成功,
    按上传失败走降级(receipt 记 degraded、不写 objects、状态不前进, 下一轮会重传)。"""
    data = tmp_path / "data"
    data.mkdir()
    _make_pf_db(data / "public_fund.db")
    server = FakeMultipartServer()
    _pfdb_env(tmp_path, monkeypatch, server)
    day = "backup/public_fund_20261129.db.gz"
    server.head_bad.add((ur.BACKUP_BUCKET, day))   # 服务端落地元数据与本夜 proof 不一致

    r = _receipt("run-c")
    assert ur._backup_public_fund_db(data, tmp_path, "20261129", receipt=r) is False
    assert r["objects"] == {}
    assert r["degraded"][0]["name"] == "public_fund", r
    assert len(server.copies()) == 1, server.copies()   # 先走复制
    assert any(c["method"] == "PUT" and c["key"] == day and "partNumber=" in c["query"]
               for c in server.calls), server.calls    # 复核失败后回退直传(分片写日 key)
    assert not (data / ".r2_db_backup_state.json").exists() or \
        "public_fund.db" not in json.loads((data / ".r2_db_backup_state.json").read_text())


def test_dns_and_enetdown_classified_as_network():
    """S1: 跨境 DNS 抖动(socket.gaierror)与网卡 down(ENETDOWN)属可重试 network, 不是 data。"""
    import errno as _errno
    import socket
    assert ur._classify_transfer_error(
        exc=socket.gaierror(-2, "Name or service not known")) == "network"
    down = OSError("network down")
    down.errno = _errno.ENETDOWN
    assert ur._classify_transfer_error(exc=down) == "network"


# ══════════════════ 2. 小库空间/流式 ══════════════════
def _make_db(path: Path, rows=50, table="t"):
    con = sqlite3.connect(path)
    con.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, v TEXT)")
    con.executemany(f"INSERT INTO {table} (v) VALUES (?)", [(f"v{i}",) for i in range(rows)])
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


def test_small_db_space_low_with_proof_uses_serialize_with_fingerprints(tmp_path, monkeypatch):
    """MUST-2(2026-11-29): 空间不足 + **有来源证明**也要走 serialize 全内存路径(旧条件
    `source is None` 让生产恒有证明的场景永远打不到), raw/tables/gzip 指纹从内存算。"""
    db = _make_db(tmp_path / "sentiment.db", rows=50, table="score_daily")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10**12, 0, 1))
    source = {"run_id": "r", "name": "sentiment", "bucket": "b",
              "key": "backup/sentiment_20260101.db.gz"}
    payload = ur._snapshot_gz_payload(db, source=source)
    raw = gzip.decompress(payload)
    assert raw[:16] == b"SQLite format 3\x00"
    # 指纹全部来自内存(不读快照文件)
    assert source["raw"] == {"sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw)}
    assert source["gzip"] == {"sha256": hashlib.sha256(payload).hexdigest(), "size": len(payload)}
    assert source["tables"]["score_daily"] == 50
    assert set(source["tables"]) == set(bsp.TABLES["sentiment"])


def test_small_db_space_low_beyond_memory_cap_degrades(tmp_path, monkeypatch):
    """真正内存都装不下(raw > 512MiB 上限)才降级; 有/无证明都一样抛 InsufficientTempSpace。"""
    db = _make_db(tmp_path / "sentiment.db")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10**12, 0, 1))
    monkeypatch.setattr(ur, "_SMALL_DB_INMEMORY_MAX", 1)
    for source in (None, {"run_id": "r", "name": "sentiment", "bucket": "b",
                          "key": "backup/sentiment_20260101.db.gz"}):
        with pytest.raises(ur.InsufficientTempSpace, match="insufficient temporary space"):
            ur._snapshot_gz_payload(db, source=source)


def test_cmd_upload_db_space_low_with_proof_serializes_and_uploads(tmp_path, monkeypatch):
    """MUST-2 端到端: 生产恒有 proof + 空间不足 ⇒ 小库仍能 serialize 全内存上传(能传就传),
    只有 public_fund(超 512MiB 大库/独立链路)记空间降级。"""
    repo = tmp_path
    data = repo / "data"
    data.mkdir()
    for name in ("sentiment", "etf_national_team", "stock_daily"):
        _make_db(data / f"{name}.db")
    _make_db(data / "public_fund.db")
    proof = data / "logs" / "proof.json"
    proof.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("REPO", str(repo))
    monkeypatch.setenv("R2_DB_BACKUP_PROOF", str(proof))
    monkeypatch.setenv("R2_DB_BACKUP_RUN_ID", "run-x")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10**12, 0, 1))
    calls = []

    def fake_s3(method, key, payload=b"", **kw):
        calls.append((method, key, payload))
        return 200, b""

    monkeypatch.setattr(ur, "s3_request", fake_s3)
    monkeypatch.setattr(ur, "_maybe_upload_weekly", lambda *a, **k: None)
    monkeypatch.setattr(ur, "_maybe_upload_monthly", lambda *a, **k: None)
    monkeypatch.setattr(ur, "_prune_r2_backup", lambda *a, **k: None)
    with pytest.raises(SystemExit) as error:
        ur.cmd_upload_db()
    assert error.value.code == 1                        # public_fund 降级 ⇒ 未全成
    receipt = json.loads(proof.read_text())
    assert set(receipt["objects"]) == {"sentiment", "etf_national_team", "stock_daily"}
    assert {d["name"] for d in receipt["degraded"]} == {"public_fund"}
    puts = [c for c in calls if c[0] == "PUT"]
    assert len(puts) == 3
    for _, key, payload in puts:
        assert gzip.decompress(payload)[:16] == b"SQLite format 3\x00", key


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
    # 把内存上限压到 1B ⇒ serialize 也装不下, 才回到「全部降级」分支(空间降级的真实边界是
    # 「库 > 内存上限」, 不再是旧代码的「有证明就降级」)。
    monkeypatch.setattr(ur, "_SMALL_DB_INMEMORY_MAX", 1)
    calls = []
    monkeypatch.setattr(ur, "s3_request", lambda *a, **k: calls.append(a) or (200, b""))
    monkeypatch.setattr(ur, "_maybe_upload_weekly", lambda *a, **k: None)
    monkeypatch.setattr(ur, "_maybe_upload_monthly", lambda *a, **k: None)
    monkeypatch.setattr(ur, "_prune_r2_backup", lambda *a, **k: None)
    # 2026-12-07 起 cmd_upload_db 备份收尾自动清 protected-versions overfit 旧版(会发
    # 列举 GET)。本用例聚焦「空间降级零外发」, 关掉自动清理保持原断言语义(prune 行为
    # 另有 test_r2_prune_overfit_staging_20261207 专项覆盖)。
    monkeypatch.setenv("R2_PROTECTED_PRUNE_DISABLE", "1")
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
    day1 = datetime.datetime(2026, 11, 28, 21, 0)
    day2 = datetime.datetime(2026, 11, 29, 21, 0)
    day3 = datetime.datetime(2026, 11, 30, 21, 0)
    d1 = bas.evaluate(state, local_rc=0, upload_rc=1, verify_rc=1, now=day1)
    assert d1["notify"] is True and d1["severity"] == "warning" and d1["streak"] == 1
    assert d1["local_ok"] is True
    d2 = bas.evaluate(state, local_rc=0, upload_rc=1, verify_rc=1, now=day2)
    assert d2["severity"] == "severe" and d2["streak"] == 2
    d3 = bas.evaluate(state, local_rc=0, upload_rc=0, verify_rc=0, now=day2)
    assert d3["notify"] is False and d3["streak"] == 0
    assert json.loads(state.read_text())["consecutive_failures"] == 0
    # 纯降级(本地成功/远端空间不足)也算失败一轮, 但仍是 warning
    d4 = bas.evaluate(state, 0, 1, 0, degraded=[{"name": "sentiment", "kind": "space"}], now=day3)
    assert d4["notify"] is True and d4["severity"] == "warning"
    assert "degraded:sentiment:space" in d4["reasons"]


def test_backup_alert_streak_counts_nights_not_rounds(tmp_path):
    """S1(2026-11-29): 同一夜因故障手动重跑多次只计 1 轮, 跨夜才 +1(任务书「连续 2 晚」口径)。"""
    state = tmp_path / "streak.json"
    night1 = datetime.datetime(2026, 11, 29, 21, 0)
    again = datetime.datetime(2026, 11, 29, 22, 40)      # 同夜重跑
    night2 = datetime.datetime(2026, 11, 30, 21, 0)
    a = bas.evaluate(state, upload_rc=1, now=night1)
    b = bas.evaluate(state, upload_rc=1, now=again)
    assert a["streak"] == 1 and a["severity"] == "warning"
    assert b["streak"] == 1 and b["severity"] == "warning", b   # 同夜不升级
    c = bas.evaluate(state, upload_rc=1, now=night2)
    assert c["streak"] == 2 and c["severity"] == "severe", c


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
    # #384 批4: backup_alert_state.py 依赖 scripts/pick_repo.py(插 scripts/ 入 sys.path 后 import),
    # 替身 layout 必须同带, 否则 ModuleNotFoundError 让降级/通知链整链失败。
    shutil.copyfile(ROOT / "scripts" / "pick_repo.py", scripts / "pick_repo.py")
    # S6(2026-11-29): stub 在失败轮写一份含 degraded 的 receipt proof, 让 backup_db.sh
    # 的 degraded 解析 + 正文「降级明细」行有端到端覆盖(旧 stub 只 exit rc, 这条路径测不到)。
    (scripts / "upload_r2.py").write_text(
        "import json, os, sys\n"
        "rc = int(os.environ.get('STUB_UPLOAD_RC', '1'))\n"
        "p = os.environ.get('R2_DB_BACKUP_PROOF')\n"
        "if rc != 0 and p:\n"
        "    open(p, 'w').write(json.dumps({'schema': 1,\n"
        "        'run_id': os.environ.get('R2_DB_BACKUP_RUN_ID'), 'complete': False, 'objects': {},\n"
        "        'degraded': [{'name': 'sentiment', 'kind': 'space', 'local_backup': 'ok'}]}))\n"
        "sys.exit(rc)\n")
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


def _shift_streak_last_run_back_one_night(repo: Path) -> None:
    """S1 测试辅助: 把连败台账 last_run 回拨一夜, 模拟「次夜再跑」。

    backup_db.sh 端到端跑没有可注入的时钟(生产不给测试留后门), 而 S1 口径是「同夜多轮只计 1 轮」,
    同一真实日内连跑两次不会升级。回拨台账日期即可复现「次日再失败」, 不改生产代码。
    """
    p = repo / "data" / "logs" / ".backup_alert_streak.json"
    state = json.loads(p.read_text())
    ts = datetime.datetime.strptime(state["last_run"], "%Y-%m-%dT%H:%M:%S")
    state["last_run"] = (ts - datetime.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S")
    p.write_text(json.dumps(state))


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
    # S6: receipt.degraded 解析 → 正文降级明细行(端到端)
    assert "降级明细：sentiment:space" in body, body
    assert "--dedup-key" in argv and "backup_chain_failure" in argv
    assert (tmp_path / "suppress.txt").read_text() == "1"   # verify 自告警被抑制

    # S1 之后连败按「自然日/夜」计数: 同一真实日内的第二次端到端跑不升级。把台账 last_run
    # 回拨一夜, 模拟「次夜再失败」, 才能验证升级路径(不改生产代码加测试时钟)。
    _shift_streak_last_run_back_one_night(repo)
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
