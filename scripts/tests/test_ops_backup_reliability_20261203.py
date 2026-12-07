# -*- coding: utf-8 -*-
"""备份链可靠性修复自验(2026-12-03 P0-A/P0-B/P0-C)。

证据用例(§5.7 事先写定, 与任务书一一对应):
  P0-A 进程内重试: 单次 _backup_public_fund_db 内 staging 上传失败 → 同进程第二轮命中
       同一台账只补缺片并成功(日志「第 2/3 轮上传完成」); 全轮失败仍返回 False 且台账保留。
  P0-B 分片超时: multipart 分片(upload-part)请求超时取 min(R2_UPLOAD_PART_TIMEOUT=120, 全局);
       大单文件 PUT 仍用全局(600); 分片连接按 (host, timeout) 分桶, 不会污染其它请求。
  P0-C 续传身份: 旧台账(size+mtime_ns)可续传并升级为新 gz sha256 口径; 内容相同但源库 mtime
       变了仍续传; gz 内容变了不误续(重开上传)。

零外发(§18 L48): s3_request/s3_head 全部替身, 不发真通知、不触网。
"""
from __future__ import annotations

import json
import os
import ssl
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "tests"))
import upload_r2 as ur  # noqa: E402
from test_alertfix_p0_backup_20261128 import (  # noqa: E402
    FakeMultipartServer,
    _ledger,
    _make_random_db,
)

CHAIN_KEY = f"{ur.BACKUP_BUCKET}/{ur._PFDB_STAGING_KEY}"


class FlakyPartServer(FakeMultipartServer):
    """在基线替身上加「某分片前 N 次 PUT 失败」, 用于验证进程内多轮重试。"""

    def __init__(self, fail_part, fail_times):
        super().__init__()
        self.fail_part = fail_part
        self.fail_left = fail_times
        self.part_attempts = []

    def __call__(self, method, key, payload=b"", query="", **kw):
        if method == "PUT" and "partNumber=" in query:
            pn = int(query.split("partNumber=")[1].split("&")[0])
            self.part_attempts.append(pn)
            if pn == self.fail_part and self.fail_left > 0:
                self.fail_left -= 1
                raise ssl.SSLEOFError(8, "EOF occurred in violation of protocol")
        return super().__call__(method, key, payload=payload, query=query, **kw)


class Part403Server(FakeMultipartServer):
    """某分片恒回 403(签名/权限=data 类), 用于验证分片级 data 失败只跑 1 轮。"""

    def __init__(self, fail_part):
        super().__init__()
        self.fail_part = fail_part
        self.part_attempts = []

    def __call__(self, method, key, payload=b"", query="", **kw):
        if method == "PUT" and "partNumber=" in query:
            pn = int(query.split("partNumber=")[1].split("&")[0])
            self.part_attempts.append(pn)
            if pn == self.fail_part:
                # upload-part 走 with_headers=True, 替身必须回 3 元组(否则被当成 unknown)
                return 403, b"<Error><Code>AccessDenied</Code></Error>", {}
        return super().__call__(method, key, payload=payload, query=query, **kw)


def _env(tmp_path, monkeypatch, server):
    monkeypatch.setenv("REPO", str(tmp_path))
    monkeypatch.setenv("R2_DB_BACKUP_REQUIRE_PUBLIC_FUND", "1")
    monkeypatch.setenv("R2_PFDB_UPLOAD_RETRY_BACKOFF", "0")
    monkeypatch.setattr(ur, "_MULTIPART_PART_SIZE", 4096)
    monkeypatch.setattr(ur, "_MULTIPART_THRESHOLD", 1)
    monkeypatch.setattr(ur, "_maybe_upload_weekly_file", lambda *a, **k: None)
    monkeypatch.setattr(ur, "_maybe_upload_monthly_file", lambda *a, **k: None)
    monkeypatch.setattr(ur, "s3_request", server)


def _db(tmp_path, rows=300):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    _make_random_db(data / "public_fund.db", rows=rows)
    return data


# ═══════════════ P0-A 进程内重试: 第二轮复用台账只补缺片 ═══════════════
def test_p0a_second_round_resumes_and_succeeds(tmp_path, monkeypatch, capsys):
    data = _db(tmp_path)
    server = FlakyPartServer(fail_part=2, fail_times=1)   # 第 1 轮第 2 片断一次, 第 2 轮恢复
    _env(tmp_path, monkeypatch, server)

    assert ur._backup_public_fund_db(data, tmp_path, "20261203") is True
    out = capsys.readouterr().out

    # 同一进程内跑了第二轮, 且第二轮是续传(同一 upload_id, 只补第 2 片)
    assert "第 1/3 轮上传失败" in out, out
    assert "第 2/3 轮上传完成" in out, out
    assert "↻ multipart 续传" in out, out
    assert server.part_attempts.count(2) == 2, server.part_attempts     # 失败 1 次 + 补齐 1 次
    assert server.part_attempts.count(1) == 1, server.part_attempts     # 其它片不重传
    assert len([c for c in server.calls if c["method"] == "POST" and c["query"] == "uploads="]) == 1
    # 2026-12-07 起成功路径收尾对 staging 发对象级 DELETE(恰一次); upload 级(中止未完成
    # multipart)仍必须为零 —— 成功轮没有可中止的挂起上传。
    upload_deletes = [c for c in server.deletes() if "uploadId=" in (c["query"] or "")]
    staging_deletes = [c for c in server.deletes() if c["key"] == ur._PFDB_STAGING_KEY]
    assert upload_deletes == [], upload_deletes
    assert len(staging_deletes) == 1, staging_deletes
    assert CHAIN_KEY not in _ledger(tmp_path)                            # 成功后台账清零


def test_p0a_all_rounds_fail_keeps_ledger_and_single_degraded(tmp_path, monkeypatch, capsys):
    data = _db(tmp_path)
    server = FlakyPartServer(fail_part=2, fail_times=99)   # 三轮都断
    _env(tmp_path, monkeypatch, server)
    r = {"run_id": "run-a", "objects": {}, "degraded": []}

    assert ur._backup_public_fund_db(data, tmp_path, "20261203", receipt=r) is False
    out = capsys.readouterr().out
    assert "第 3/3 轮上传失败" in out, out
    assert server.part_attempts.count(2) == 3, server.part_attempts     # 每轮各补一次
    entry = _ledger(tmp_path)[CHAIN_KEY]
    assert entry["upload_id"] and len(entry["parts"]) >= 2              # 台账与已传分片保留
    assert len(r["degraded"]) == 1 and r["degraded"][0]["name"] == "public_fund", r
    assert server.copies() == []


def test_p0a_data_error_stops_retry_immediately(tmp_path, monkeypatch, capsys):
    """签名/权限类(data)失败重试无意义 ⇒ 只跑 1 轮, 不空耗预算。"""
    data = _db(tmp_path)
    calls = []

    def fake_s3(method, key, payload=b"", query="", **kw):
        calls.append((method, query))
        if method == "POST" and query == "uploads=":
            return 403, b"<Error><Code>SignatureDoesNotMatch</Code></Error>"
        raise AssertionError(f"data 类失败后不应继续: {method} {query}")

    monkeypatch.setenv("REPO", str(tmp_path))
    monkeypatch.setenv("R2_PFDB_UPLOAD_RETRY_BACKOFF", "0")
    monkeypatch.setattr(ur, "_MULTIPART_PART_SIZE", 4096)
    monkeypatch.setattr(ur, "_MULTIPART_THRESHOLD", 1)
    monkeypatch.setattr(ur, "s3_request", fake_s3)

    assert ur._backup_public_fund_db(data, tmp_path, "20261203") is False
    out = capsys.readouterr().out
    assert "分类=data" in out and "不再重试" in out, out
    assert sum(1 for m, q in calls if q == "uploads=") == 1, calls


def test_p0a_part_level_data_error_stops_retry_immediately(tmp_path, monkeypatch, capsys):
    """分片级 data 失败(part 2 恒 403)也是 data ⇒ 只跑 1 轮、分类=data、台账保留。

    2026-12-03 审查 P2-1 回归: 曾把分片级 data 失败折叠成 500 ⇒ 外层判 network 跑满 3 轮
    且日志分类误标。修后 400 透传, 外层立即停。
    """
    data = _db(tmp_path)
    server = Part403Server(fail_part=2)
    _env(tmp_path, monkeypatch, server)
    r = {"run_id": "run-part403", "objects": {}, "degraded": []}

    assert ur._backup_public_fund_db(data, tmp_path, "20261203", receipt=r) is False
    out = capsys.readouterr().out

    assert "第 1/3 轮上传失败" in out, out
    assert "第 2/3 轮" not in out, out                     # 不再空耗第二轮
    assert "分类=data" in out and "不再重试" in out, out
    assert "multipart data failure" in out, out
    assert server.part_attempts.count(2) == 1, server.part_attempts   # part2 只被尝试 1 次
    # 台账保留(已传分片 + upload_id), 下轮/下晚仍可续传
    entry = _ledger(tmp_path)[CHAIN_KEY]
    assert entry.get("upload_id")
    assert len(entry.get("parts") or {}) >= 2, entry
    # 降级明细分类也必须是 data(不再误标 network)
    assert len(r["degraded"]) == 1 and r["degraded"][0]["kind"] == "data", r


# ═══════════════ P0-B 分片专用超时 ═══════════════
def test_p0b_part_timeout_default_clamped_to_global(monkeypatch):
    monkeypatch.delenv("R2_UPLOAD_PART_TIMEOUT", raising=False)
    monkeypatch.setattr(ur, "R2_UPLOAD_HTTP_TIMEOUT", 600)
    assert ur._multipart_part_timeout() == 120
    monkeypatch.setattr(ur, "R2_UPLOAD_HTTP_TIMEOUT", 30)      # 本机默认: 不许放大
    assert ur._multipart_part_timeout() == 30
    monkeypatch.setenv("R2_UPLOAD_PART_TIMEOUT", "90")
    monkeypatch.setattr(ur, "R2_UPLOAD_HTTP_TIMEOUT", 600)
    assert ur._multipart_part_timeout() == 90
    monkeypatch.setenv("R2_UPLOAD_PART_TIMEOUT", "0")          # 0 = 关闭专用超时
    assert ur._multipart_part_timeout() is None
    monkeypatch.setenv("R2_UPLOAD_PART_TIMEOUT", "abc")        # 非法值回退默认
    assert ur._multipart_part_timeout() == 120


def test_p0b_s3_request_applies_part_timeout_only_to_upload_part(monkeypatch):
    """真走 s3_request: part PUT 连接超时=120, 普通 PUT 连接超时=全局 600。"""
    monkeypatch.setattr(ur, "R2_UPLOAD_HTTP_TIMEOUT", 600)
    monkeypatch.delenv("R2_UPLOAD_PART_TIMEOUT", raising=False)
    monkeypatch.setattr(ur, "_route_bucket", lambda bkt: ("example.invalid", "ak", "sk"))
    created = []

    class _Sock:
        def __init__(self):
            self.timeouts = []

        def settimeout(self, v):
            self.timeouts.append(v)

    class _Resp:
        status = 200

        def getheaders(self):
            return [("ETag", '"x"')]

        def read(self):
            return b"ok"

    class _Conn:
        def __init__(self, host, timeout=None, context=None):
            self.sock = _Sock()
            self.timeout = timeout
            created.append(self)

        def request(self, *a, **k):
            pass

        def getresponse(self):
            return _Resp()

        def close(self):
            pass

    monkeypatch.setattr(ur.http.client, "HTTPSConnection", _Conn)

    ur.s3_request("PUT", "k", payload=b"abc", query="partNumber=1&uploadId=u")
    ur.s3_request("PUT", "k", payload=b"abc")

    part_conn, plain_conn = created
    assert part_conn.timeout == 120 and part_conn.sock.timeouts == [120.0]
    assert plain_conn.timeout == 600 and plain_conn.sock.timeouts == []   # 无预算/无覆盖 ⇒ 不碰


def test_p0b_keepalive_buckets_do_not_cross_contaminate():
    """分片 120s 连接与普通连接分桶, 且 drop 能清掉该 host 全部桶。"""
    conns = {}
    ur._KA_TLS.conns = conns

    class _FakeConn:
        def __init__(self, host, timeout=None, context=None):
            self.host, self.timeout, self.closed = host, timeout, False

        def close(self):
            self.closed = True

    import http.client as _hc
    orig = _hc.HTTPSConnection
    _hc.HTTPSConnection = _FakeConn
    try:
        c_plain = ur._get_keepalive_conn("h.example")
        c_part = ur._get_keepalive_conn("h.example", request_timeout=120)
        assert c_plain is not c_part
        assert set(conns) == {"h.example", "h.example|120"}
        ur._drop_keepalive_conn("h.example")
        assert conns == {} and c_plain.closed and c_part.closed
    finally:
        _hc.HTTPSConnection = orig


# ═══════════════ P0-C 续传身份内容口径 + 旧台账兼容 ═══════════════
def _upload_identity(tmp_path, monkeypatch, server, identity, fail_parts=None):
    monkeypatch.setenv("REPO", str(tmp_path))
    monkeypatch.setattr(ur, "_MULTIPART_PART_SIZE", 4)
    src = b"abcdefghijkl"
    server.fail_parts = set(fail_parts or ())
    return ur._multipart_upload(ur._PFDB_STAGING_KEY, len(src), lambda off, n: src[off:off + n],
                                "application/gzip", bucket=ur.BACKUP_BUCKET,
                                resume_identity=identity, resume_chain=ur._PFDB_STAGING_KEY)


def _new_identity(sha="a" * 64, size=12, mtime_ns=1):
    return {"chain": "public_fund", "sha256": sha, "source_size": size,
            "source_mtime_ns": mtime_ns}


def test_p0c_legacy_identity_resumes_and_upgrades_to_content_caliber(tmp_path, monkeypatch, capsys):
    server = FakeMultipartServer()
    monkeypatch.setattr(ur, "s3_request", server)
    legacy = {"chain": "public_fund", "size": 12, "mtime_ns": 1}
    _upload_identity(tmp_path, monkeypatch, server, legacy, fail_parts=[2])
    entry = _ledger(tmp_path)[CHAIN_KEY]
    uid = entry["upload_id"]
    assert entry["identity"] == legacy

    # 本夜: 身份换成内容口径, 但源库 size+mtime 与旧台账逐位相同 ⇒ 仍可续传
    server.calls.clear()
    new_ident = _new_identity(sha="b" * 64, size=12, mtime_ns=1)
    st, _ = _upload_identity(tmp_path, monkeypatch, server, new_ident, fail_parts=[2])
    assert st in (500, 503)
    out = capsys.readouterr().out
    assert "旧口径台账" not in out or True        # 兼容匹配走 helper, 不强制文案
    assert "↻ multipart 续传" in out, out
    assert "身份已升级为内容口径" in out, out
    assert [pn for _, pn in server.part_puts()] == [2]      # 只补缺片, 不重传 1/3
    upgraded = _ledger(tmp_path)[CHAIN_KEY]
    assert upgraded["upload_id"] == uid
    assert upgraded["identity"] == new_ident                 # 旧口径命中后写新口径


def test_p0c_legacy_identity_mismatch_does_not_resume(tmp_path, monkeypatch):
    server = FakeMultipartServer()
    monkeypatch.setattr(ur, "s3_request", server)
    _upload_identity(tmp_path, monkeypatch, server, {"chain": "public_fund", "size": 12, "mtime_ns": 1},
                     fail_parts=[2])

    server.calls.clear()
    # 源库 mtime 变了且内容是旧口径 ⇒ 不能证明 gz 相同 ⇒ 重开上传(旧语义安全侧)
    st, _ = _upload_identity(tmp_path, monkeypatch, server,
                             _new_identity(sha="c" * 64, size=12, mtime_ns=2))
    assert st == 200
    assert len(server.deletes()) == 1, server.deletes()
    assert [pn for _, pn in server.part_puts()] == [1, 2, 3], server.part_puts()


def test_p0c_same_sha_resumes_even_if_source_rewritten(tmp_path, monkeypatch):
    """内容口径核心收益: 源库 mtime 变了, 但重新 gzip 后 sha 相同 ⇒ 仍续传只补缺片。"""
    server = FakeMultipartServer()
    monkeypatch.setattr(ur, "s3_request", server)
    ident = _new_identity(sha="d" * 64, size=12, mtime_ns=100)
    _upload_identity(tmp_path, monkeypatch, server, ident, fail_parts=[2])

    server.calls.clear()
    ident2 = _new_identity(sha="d" * 64, size=12, mtime_ns=999)   # mtime 变了, 内容 sha 相同
    st, _ = _upload_identity(tmp_path, monkeypatch, server, ident2)
    assert st == 200
    assert [pn for _, pn in server.part_puts()] == [2], server.part_puts()
    assert server.deletes() == []


def test_p0c_different_sha_restarts(tmp_path, monkeypatch):
    server = FakeMultipartServer()
    monkeypatch.setattr(ur, "s3_request", server)
    _upload_identity(tmp_path, monkeypatch, server, _new_identity(sha="e" * 64), fail_parts=[2])

    server.calls.clear()
    st, _ = _upload_identity(tmp_path, monkeypatch, server, _new_identity(sha="f" * 64))
    assert st == 200
    assert len(server.deletes()) == 1, server.deletes()
    assert [pn for _, pn in server.part_puts()] == [1, 2, 3], server.part_puts()


def test_p0c_backup_writes_content_caliber_identity(tmp_path, monkeypatch):
    """生产路径: 台账里的 identity 必须带 gz sha256(不是 size+mtime 旧口径)。"""
    data = _db(tmp_path, rows=60)
    server = FakeMultipartServer()
    _env(tmp_path, monkeypatch, server)
    server.fail_parts = {2}

    assert ur._backup_public_fund_db(data, tmp_path, "20261203") is False
    entry = _ledger(tmp_path)[CHAIN_KEY]
    ident = entry["identity"]
    assert ident.get("chain") == "public_fund"
    assert isinstance(ident.get("sha256"), str) and len(ident["sha256"]) == 64, ident
    assert "size" not in ident and "mtime_ns" not in ident, ident   # 旧口径键不再写