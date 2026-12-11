# -*- coding: utf-8 -*-
"""public_fund.db 备份第二层(备用机 mac standby 纳入)的自测(2026-12-11)。

背景(用户 2026-12-11 拍板「按建议走」): public_fund.db 此前只有 R2 备份桶一层异地
副本, 11-01/02 两晚因云上临时空间不足单层断档(pending #373)。方案 C = 备用机 mac
standby 同步链作为第二层(独立机器/独立磁盘/独立保留, 复用 2026-11-14 起已活在生产的
standby_sync 全链, 云上零新增定时任务), 落点三处:
  ① scripts/standby_manifest.py: OPTIONAL_DBS=("public_fund",) —— 同轮 upload-db
     receipt 里有它且有真实指纹 ⇒ 列进清单 files; 缺席/形状非法 ⇒ 顶层 excluded 如实
     登记(不编造、不拒发整份清单、不进 REQUIRED_DBS);
  ② scripts/standby_sync.py R2Source.fetch_file: 整对象读内存改流式(0.94GB gz 进
     清单后, 旧 `resp.read()` 会每日 ~1GB 级内存尖峰);
  ③ docs/backup-restore.md / ops/standby/README.md 两层拓扑+留档天数文档(另有
     形状断言用例)。

覆盖(与任务书证据用例逐条对齐):
  ① receipt 含 public_fund → manifest files 列 pfdb 且指纹逐字段==receipt(第二层
     数据源=日备主链产物, 不编造) + excluded 空 + 契约 normalize PASS;
  ② receipt 缺 public_fund(未变更跳过/降级夜) → 清单照发, excluded[0].name ==
     "public_fund"(兼容既有 test_standby_manifest_sigv4_20261115.py:171 断言),
     files 无编造条目;
  ③ receipt 有 public_fund 但形状非法(缺指纹) → 按「缺席」处理不拒发(三个「不」);
  ④ build→publish 桩: 含 pfdb 的清单走临时 key→CopyObject→删临时主链发布成功;
  ⑤ R2Source.fetch_file 流式: 内容逐位一致 + .part 原子替换(成功后无残留/失败旧
     dest 不被破坏) + 响应从不整读(每次 read ≤ 1MiB) + 不经 _s3_get;
  ⑥ verify_staged 对含 pfdb 条目的清单走通(size/sha256_gz/sha256_uncompressed/
     SQLite integrity + tables 行数全链真消费), 行数不足反例必报错。

零网络 / 零外发 / 零真桶: 全部桩化(§18 L48), 只用临时目录里的小 SQLite 文件。
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

import standby_manifest
import standby_sync

ROOT = Path(__file__).absolute().parent.parent.parent
SCRIPTS = ROOT / "scripts"

BUCKET = "signal-backup2"
RUN_ID = "run-20261211-1"
STATE_KEY = "backup/state_20261211_0630.tar.gz"
PF_KEY = "backup/public_fund_20261211.db.gz"


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


# ---------------------------------------------------------------- 夹具(同既有范式) ---

def _make_set(tmp_path: Path, db_cutoff: str = "2026-12-09") -> Path:
    set_dir = tmp_path / "set-1"
    set_dir.mkdir(parents=True)
    (set_dir / "manifest.json").write_text(json.dumps({
        "schema": "trade-state-capture-v1",
        "capture_set_id": "cs-1",
        "status": "captured",
        "uploadable": True,
        "complete": True,
        "db_cutoff": {"date": db_cutoff, "all_databases_covered": True},
        "common_business_cutoff": {"date": "2026-12-10"},
        "archive": {"status": "uploaded", "key": STATE_KEY, "bucket": BUCKET},
    }), encoding="utf-8")
    return set_dir


def _db_receipt(run_id: str = RUN_ID, pf_entry: dict | None = ...,
                pf_raw: bytes = b"pfdb-raw-bytes") -> dict:
    """upload-db receipt 替身; pf_entry 三态: ...=生成合法 pfdb 条目, None=缺席, dict=定制。"""
    objs = {}
    for name in standby_manifest.REQUIRED_DBS:
        raw = f"{name}-raw-bytes".encode()
        gz = b"GZ" + raw
        objs[name] = {
            "run_id": run_id, "name": name, "bucket": BUCKET,
            "key": f"backup/{name}_20261211.db.gz",
            "raw": {"sha256": _sha(raw), "size": len(raw)},
            "gzip": {"sha256": _sha(gz), "size": len(gz)},
            "tables": {"score_daily": 3},
        }
    if pf_entry is ...:
        gz = b"GZ" + pf_raw
        pf_entry = {
            "run_id": run_id, "name": "public_fund", "bucket": BUCKET,
            "key": PF_KEY,
            "raw": {"sha256": _sha(pf_raw), "size": len(pf_raw)},
            "gzip": {"sha256": _sha(gz), "size": len(gz)},
            "tables": {"fund_daily_nav": 24000, "fund_basic": 11000},
        }
    if pf_entry is not None:
        objs["public_fund"] = pf_entry
    return {"schema": 1, "run_id": run_id, "complete": True, "objects": objs}


def _state_receipt(run_id: str = RUN_ID) -> dict:
    return {"schema": 1, "run_id": run_id, "complete": True, "objects": {
        "state_capture": {
            "run_id": run_id, "name": "state_capture", "bucket": BUCKET,
            "key": STATE_KEY,
            "gzip": {"sha256": _sha(b"gz-bytes"), "size": 8,
                     "uncompressed_sha256": _sha(b"tar-body-bytes"),
                     "uncompressed_size": len(b"tar-body-bytes")},
        }}}


# ------------------------------------------- ① 有 pfdb: 列进 files, 指纹逐字段相等 ---

def test_manifest_includes_public_fund_with_receipt_fingerprints(tmp_path):
    manifest = standby_manifest.build_standby_manifest(
        _make_set(tmp_path), _db_receipt(), _state_receipt())
    by_name = {f["name"]: f for f in manifest["files"]}
    assert "public_fund.db" in by_name, "成功夜 receipt 有 pfdb 指纹 ⇒ 必须列进清单"
    pf = by_name["public_fund.db"]
    ent = _db_receipt()["objects"]["public_fund"]
    assert pf["key"] == PF_KEY and pf["role"] == "db"
    assert pf["size"] == ent["gzip"]["size"]
    assert pf["sha256_gz"] == ent["gzip"]["sha256"]
    assert pf["sha256_uncompressed"] == ent["raw"]["sha256"]
    assert pf["size_uncompressed"] == ent["raw"]["size"]
    assert pf["tables"] == {"fund_daily_nav": 24000, "fund_basic": 11000}
    # 已列进 files ⇒ excluded 不再重复登记
    assert manifest["excluded"] == []
    # 契约以 standby_sync 为准(单一事实源), 且 db role 对象被计入恢复范围
    norm = standby_sync.normalize_manifest(manifest)
    assert "db" in {f["role"] for f in norm["files"]}
    # 第二层数据源 = 日备主链 receipt(不编造): REQUIRED_DBS 照旧 4 个不受影响
    assert {f["name"] for f in manifest["files"]} >= \
        {f"{n}.db" for n in standby_manifest.REQUIRED_DBS} | {"public_fund.db"}


# --------------------------------------------- ② 缺 pfdb: 清单照发 + excluded 登记 ---

def test_manifest_absent_public_fund_still_publishes_with_exclusion(tmp_path):
    manifest = standby_manifest.build_standby_manifest(
        _make_set(tmp_path), _db_receipt(pf_entry=None), _state_receipt())
    assert all(f["name"] != "public_fund.db" for f in manifest["files"]), \
        "缺席夜不得编造 pfdb 条目"
    assert len(manifest["excluded"]) == 1
    assert manifest["excluded"][0]["name"] == "public_fund"
    assert "public_fund" in manifest["excluded"][0]["reason"]
    # 小库照常列全(缺席不拒发整份清单, 防一晚 pfdb 缺席放大故障)
    standby_sync.normalize_manifest(manifest)   # 契约 PASS


def test_manifest_absent_public_fund_keeps_required_dbs(tmp_path):
    """缺席夜 REQUIRED_DBS 一个不少 —— 备用机小库同步不因 pfdb 缺席中断。"""
    manifest = standby_manifest.build_standby_manifest(
        _make_set(tmp_path), _db_receipt(pf_entry=None), _state_receipt())
    names = {f["name"] for f in manifest["files"]}
    for n in standby_manifest.REQUIRED_DBS:
        assert f"{n}.db" in names


# ---------------------------------- ③ pfdb 形状非法: 按缺席处理, 不拒发不编造 ---

def test_manifest_public_fund_bad_shape_treated_as_absent(tmp_path):
    bad = {"key": PF_KEY, "gzip": {"size": 123}, "raw": {"size": 456}}  # 缺两个 sha256
    manifest = standby_manifest.build_standby_manifest(
        _make_set(tmp_path), _db_receipt(pf_entry=bad), _state_receipt())
    assert all(f["name"] != "public_fund.db" for f in manifest["files"])
    assert manifest["excluded"][0]["name"] == "public_fund"


def test_manifest_public_fund_bad_key_treated_as_absent(tmp_path):
    ent = _db_receipt()["objects"]["public_fund"]
    ent["key"] = "weekly/public_fund_20261211.db.gz"   # 非 backup/ 日 key 前缀
    manifest = standby_manifest.build_standby_manifest(
        _make_set(tmp_path), _db_receipt(pf_entry=ent), _state_receipt())
    assert all(f["name"] != "public_fund.db" for f in manifest["files"])
    assert manifest["excluded"][0]["name"] == "public_fund"


# ------------------------------------------------ ④ build→publish 桩: 主链发布 ---

class _StubS3:
    def __init__(self):
        self.calls = []
        self.tmp_body = b""

    def request(self, method, key, payload=b"", **kwargs):
        self.calls.append((method, key))
        if method == "PUT" and key.startswith(standby_manifest.TMP_PREFIX):
            self.tmp_body = payload
            return 200, b""
        if method == "PUT" and key == standby_manifest.LATEST_KEY:
            return 200, b"<CopyObjectResult><ETag>\"x\"</ETag></CopyObjectResult>"
        return 200, b""

    def head(self, key, bucket=None, with_len=False):
        return (200, "etag", len(self.tmp_body))


def test_publish_includes_public_fund_file(tmp_path):
    manifest = standby_manifest.build_standby_manifest(
        _make_set(tmp_path), _db_receipt(), _state_receipt())
    stub = _StubS3()
    key = standby_manifest.publish_standby_manifest(
        manifest, s3_request=stub.request, s3_head=stub.head, bucket=BUCKET)
    assert key == standby_manifest.LATEST_KEY
    # 发布体 = manifest 序列化, 其中真实含 pfdb 条目(第二层通过既有发布主链下发)
    body = json.loads(stub.tmp_body.decode("utf-8"))
    assert any(f["key"] == PF_KEY for f in body["files"])


# --------------------------------------- ⑤ R2Source.fetch_file 流式(.part+原子替换) ---

class _FakeResp:
    """urlopen 响应替身: 只允许按块读, 记录每次 read 的 n(证明从不整读)。"""

    def __init__(self, payload: bytes, fail_after: int | None = None):
        self._buf = io.BytesIO(payload)
        self._left = fail_after
        self.read_sizes: list[int] = []

    def read(self, n: int = -1):
        self.read_sizes.append(n)
        if self._left is not None and len(self.read_sizes) > self._left:
            raise OSError("network reset mid-stream")
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _r2_source() -> standby_sync.R2Source:
    return standby_sync.R2Source(
        "https://acct123.r2.cloudflarestorage.com", BUCKET,
        "AKIAEXAMPLEKEY0001", "sk-example-secret-value-0001",
        standby_manifest.LATEST_KEY, timeout=30)


def _patch_urlopen(monkeypatch, resp):
    monkeypatch.setattr(standby_sync.urllib.request, "urlopen",
                        lambda req, timeout=None, context=None: resp)


def test_fetch_file_streams_content_identical_no_part_left(tmp_path, monkeypatch):
    payload = bytes(range(256)) * 4096   # 1 MiB, > 单块 1MiB ⇒ 至少 2 次 read
    resp = _FakeResp(payload)
    _patch_urlopen(monkeypatch, resp)
    # 旧实现的整读入口必须不再被走(经 _s3_get ⇒ AssertionError)
    monkeypatch.setattr(
        standby_sync.R2Source, "_s3_get",
        lambda self, key: (_ for _ in ()).throw(AssertionError("不得整读进内存")))
    dest = tmp_path / "public_fund_20261211.db.gz"
    _r2_source().fetch_file(PF_KEY, dest)
    assert dest.read_bytes() == payload, "流式落盘内容必须与对象逐位一致"
    assert not dest.with_name(dest.name + ".part").exists(), \
        "成功后 .part 必须被原子替换清掉"
    assert resp.read_sizes and all(n == 1 << 20 for n in resp.read_sizes), \
        "必须按 1MiB 块流式读, 不得整对象进内存"


def test_fetch_file_midstream_failure_keeps_old_dest(tmp_path, monkeypatch):
    payload = b"old-version-bytes"
    dest = tmp_path / "public_fund_20261211.db.gz"
    dest.write_bytes(payload)   # 上一轮已固化的旧版本
    _patch_urlopen(monkeypatch, _FakeResp(b"new-but-broken", fail_after=1))
    with pytest.raises(OSError):
        _r2_source().fetch_file(PF_KEY, dest)
    assert dest.read_bytes() == payload, "中途失败不得破坏旧 dest(下一轮重试)"
    assert dest.with_name(dest.name + ".part").exists(), \
        "失败残留 .part 交由调用方清理路径处理(语义与旧实现一致)"


# -------------------------------- ⑥ verify_staged: pfdb 条目真被全链校验消费 ---

def _make_gz_db(tmp_path: Path, name: str, rows: int) -> tuple[Path, bytes, bytes]:
    raw_path = tmp_path / f"{name}.db"
    con = sqlite3.connect(str(raw_path))
    con.execute("CREATE TABLE fund_daily_nav (id INTEGER PRIMARY KEY, d TEXT)")
    con.executemany("INSERT INTO fund_daily_nav (d) VALUES (?)",
                    [(f"d{i}",) for i in range(rows)])
    con.commit()
    con.close()
    raw = raw_path.read_bytes()
    gz_path = tmp_path / f"{name}.db.gz"
    with open(raw_path, "rb") as f, gzip.open(gz_path, "wb") as g:
        shutil.copyfileobj(f, g)
    return gz_path, raw, gz_path.read_bytes()


def _pf_manifest(tmp_path: Path, rows: int, tables_expect: dict) -> dict:
    gz_path, raw, gz = _make_gz_db(tmp_path, "public_fund", rows)
    manifest = {
        "schema_version": 1, "complete": True,
        "business_date": "2026-12-09", "source_run": RUN_ID,
        "files": [{
            "key": PF_KEY, "role": "db", "name": "public_fund.db",
            "size": len(gz), "sha256_gz": _sha(gz),
            "sha256_uncompressed": _sha(raw), "size_uncompressed": len(raw),
            "tables": tables_expect,
        }],
    }
    return standby_sync.normalize_manifest(manifest), gz_path


def test_verify_staged_passes_with_public_fund_entry(tmp_path):
    manifest, gz_path = _pf_manifest(tmp_path, rows=5, tables_expect={"fund_daily_nav": 3})
    staging = tmp_path / "staging"
    (staging / "backup").mkdir(parents=True)
    shutil.copyfile(gz_path, staging / PF_KEY)
    errs = standby_sync.verify_staged(
        manifest, staging, tmp_path / "scratch", log=lambda msg: None)
    assert errs == [], f"pfdb 条目应走通全链校验(size/sha/integrity/tables): {errs}"


def test_verify_staged_flags_public_fund_row_shortfall(tmp_path):
    # 实际 3 行 < 期望 5 行 ⇒ 必须报 pfdb 对象(证明 tables 契约真被消费, 非摆设)
    manifest, gz_path = _pf_manifest(tmp_path, rows=3, tables_expect={"fund_daily_nav": 5})
    staging = tmp_path / "staging"
    (staging / "backup").mkdir(parents=True)
    shutil.copyfile(gz_path, staging / PF_KEY)
    errs = standby_sync.verify_staged(
        manifest, staging, tmp_path / "scratch", log=lambda msg: None)
    assert any(PF_KEY in e and "行数" in e for e in errs), errs


def test_verify_staged_flags_public_fund_corruption(tmp_path):
    manifest, gz_path = _pf_manifest(tmp_path, rows=3, tables_expect={"fund_daily_nav": 1})
    staging = tmp_path / "staging"
    (staging / "backup").mkdir(parents=True)
    bad = staging / PF_KEY
    bad.write_bytes(gz_path.read_bytes()[:-2] + b"xx")   # sha256_gz 必然不符
    errs = standby_sync.verify_staged(
        manifest, staging, tmp_path / "scratch", log=lambda msg: None)
    assert any(PF_KEY in e and "sha256_gz" in e for e in errs), errs


# ------------------------------ 主链接线形状(第二层数据源=upload-db receipt 之后) ---

def test_standby_manifest_gate_comes_after_upload_db_in_backup_db_sh():
    """第二层发布点仍在 upload-db(receipt 落盘)之后的既有门控块内(不新增定时任务)。

    与既有 test_backup_db_gate_defaults_off_and_runs_after_upload_db
    (test_standby_manifest_sigv4_20261115.py)同锚点, 本条钉「pfdb 进清单不改变
    调用位置」: 云上链仍是 backup_db.sh → upload-db → standby-manifest。
    """
    text = (SCRIPTS / "backup_db.sh").read_text(encoding="utf-8")
    upload_db_call = text.index('upload_r2.py" upload-db')
    manifest_call = text.index('"$PY" "$REPO/scripts/upload_r2.py" standby-manifest')
    assert upload_db_call < manifest_call
