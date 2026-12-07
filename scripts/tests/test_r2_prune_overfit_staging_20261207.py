# -*- coding: utf-8 -*-
"""R2 备份桶压容量第二批(2026-12-07 用户拍板)自测: overfit 两键旧版裁剪 + public_fund
staging 成功后清理。

背景(任务书 /tmp/task-r2-prune-overfit-staging-20261207.md, 逐对象实测 2026-12-07 22:58):
  A. protected-versions/v1/<BUCKET>/data/overfit_monitor{,_ext}.json/ 自 2026-11-11 起逐日
     累积无裁剪(ext 19 版 0.362GB + plain 20 版 0.120GB, 日增约 25MB)——扩展现有 nav 裁剪
     为通用前缀裁剪, cmd_upload_db 备份收尾后自动 apply; CLI 加 --scope nav|data|all。
  B. backup_db/public_fund.db.gz(0.942GB)是大库 multipart staging, 日 key 落地+proof 复核
     通过后属同一内容重复份——成功路径后 DELETE; 失败/中止路径绝不删(保留跨晚续传)。

覆盖:
  ① data 目标常量(前缀随 BUCKET 走/两正则严格且互不交叉匹配/窗口 1 天);
  ② _prune_protected_data_versions 保留三类(最新一版/窗口内/journal)+ 其余删 + 跨目标
     不互删 + 形态异常保底零动作;
  ③ dry-run 零删除 / --expect 合计计数闸门(不符整轮零删);
  ④ cmd_upload_db 源码形状(挂载点在 _prune_r2_backup 之后 / try 包住 / 警告前缀 /
     DISABLE env 同 nav 开关);
  ⑤ CLI --scope: 默认 nav 向后兼容 / data 只清两数据键 / all 与 --expect 互斥拒跑;
  ⑥ nav 薄包装行为不变(保留三类/日志 tag 逐字保持 protected-nav-prune);
  ⑦ staging 三态: 成功(上传+复制+proof 通过)→ DELETE staging 且备份成功; 上传失败 →
     不删; 复制+回退直传双失败 → 不删; 删除非 204 / 抛异常 → 备份仍成功且只警告。

零网络 / 零外发(§25): s3_request/_list_objects/_protected_journal_backup_keys/
上传链全部替身, 绝不触碰真实 R2 对象(本测试本身也不做任何真删)。
时间注入(L51): 全部用例显式传 now=NOW, 不依赖真实当前日。
"""
from __future__ import annotations

import inspect
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "scripts" / "lib"))
sys.path.insert(0, str(REPO))          # 跨测试模块导入(scripts/tests, pytest prepend 已含)
sys.path.insert(0, str(Path(__file__).resolve().parent))

import upload_r2 as ur  # noqa: E402
from test_alertfix_p0_backup_20261128 import (  # noqa: E402
    FakeMultipartServer, _make_pf_db, _receipt)

NOW = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)


# ══════════════════════ A. overfit 两键旧版裁剪 ══════════════════════
def _obj(key, days_ago, size=1000):
    return {"key": key, "size": size, "last_modified": NOW - timedelta(days=days_ago)}


def _target_fixture():
    """两目标假集合, 覆盖保留三类 + 删除 + 形态异常。

    注意与 nav 不同: overfit 两键各自**只有一个原始 key**(单文件多版本快照), 所以每目标
    latest 只有一版 —— in_window / journal 类必须配更新兄弟版本才不会被 latest 顺带占位:
      ext(overfit_monitor_ext.json, 唯一原始 key):
        b(10d) → 删 | c(2d) → latest(超 1 天窗但最新) | a(5d) → journal(引用救回)
      plain(overfit_monitor.json, 唯一原始 key):
        d(3d) → 删 | e(2d) → 删(非最新非窗口非引用) | 1(0.5d) → in_window
        | 2(0.25d) → latest | not-a-sha → 形态异常保底零动作
    合计待删 = 3。
    """
    ext_prefix, plain_prefix = ur._PROTECTED_OVERFIT_TARGETS[0][1], ur._PROTECTED_OVERFIT_TARGETS[1][1]
    ext_jrnl = f"{ext_prefix}{'a' * 64}"
    objs = [
        _obj(f"{ext_prefix}{'b' * 64}", days_ago=10),
        _obj(f"{ext_prefix}{'c' * 64}", days_ago=2),
        _obj(ext_jrnl, days_ago=5),
        _obj(f"{plain_prefix}{'d' * 64}", days_ago=3),
        _obj(f"{plain_prefix}{'e' * 64}", days_ago=2),
        _obj(f"{plain_prefix}{'1' * 64}", days_ago=0.5),
        _obj(f"{plain_prefix}{'2' * 64}", days_ago=0.25),
        _obj(f"{plain_prefix}not-a-sha", days_ago=400),
    ]
    return objs, {ext_jrnl}


class _DeleteRecorder:
    """s3_request 替身: 只接受 DeleteObjects(POST ?delete= + Content-MD5), 记录已删 key。"""

    def __init__(self):
        self.done = set()
        self.calls = []

    def __call__(self, method, key, payload=b"", query="", bucket=None,
                 content_type="", extra_headers=None, **kw):
        self.calls.append({"method": method, "query": query})
        assert method == "POST" and query == "delete=", f"应为 DeleteObjects: {method} {query}"
        assert extra_headers and extra_headers.get("content-md5"), "Content-MD5 必带"
        for k in re.findall(r"<Key>([^<]+)</Key>", payload.decode("utf-8")):
            self.done.add(k)
        n = payload.decode("utf-8").count("<Object>")
        return 200, (f"<DeleteResult>{'<Deleted/>' * n}</DeleteResult>").encode("utf-8")


def _mount_data(monkeypatch, objs, journal):
    fake = _DeleteRecorder()

    def fake_list(prefix, bucket=None):
        return [o for o in objs if o["key"].startswith(prefix) and o["key"] not in fake.done]

    monkeypatch.setattr(ur, "_list_objects", fake_list)
    monkeypatch.setattr(ur, "_protected_journal_backup_keys", lambda root=None: (set(journal), 0))
    monkeypatch.setattr(ur, "s3_request", fake)
    return fake


# ── ① 常量即拍板 ─────────────────────────────────────────────────────────────
def test_data_targets_constants():
    assert ur._PROTECTED_DATA_PRUNE_WINDOW_DAYS == 1, "overfit 两键窗口应为 1 天(同 nav 拍板)"
    names = [t[0] for t in ur._PROTECTED_OVERFIT_TARGETS]
    assert names == ["overfit_monitor_ext.json", "overfit_monitor.json"]
    for name, prefix, regex in ur._PROTECTED_OVERFIT_TARGETS:
        assert prefix == f"protected-versions/v1/{ur.BUCKET}/data/{name}/", \
            f"前缀必须随 BUCKET 常量拼, 不硬编码桶名: {prefix}"
    ext_re = ur._PROTECTED_OVERFIT_TARGETS[0][2]
    plain_re = ur._PROTECTED_OVERFIT_TARGETS[1][2]
    # 两正则严格形态 + 互不交叉匹配(ext 键不得命中 plain 正则, 反之亦然)
    ext_key = f"protected-versions/v1/some-bucket/data/overfit_monitor_ext.json/{'a' * 64}"
    plain_key = f"protected-versions/v1/some-bucket/data/overfit_monitor.json/{'a' * 64}"
    assert ext_re.match(ext_key) and not ext_re.match(plain_key)
    assert plain_re.match(plain_key) and not plain_re.match(ext_key)
    # 非 64hex / 其它前缀一律不匹配
    assert not plain_re.match(f"protected-versions/v1/some-bucket/data/overfit_monitor.json/xyz")
    assert not plain_re.match(f"protected-versions/v1/some-bucket/nav_bucket/x.json/{'a' * 64}")


# ── ② 保留三类 + 其余删 + 跨目标不互删 + 形态异常保底 ────────────────────────
def test_data_prune_keep_three_delete_two_per_target(monkeypatch):
    objs, journal = _target_fixture()
    fake = _mount_data(monkeypatch, objs, journal)
    ext_prefix, plain_prefix = ur._PROTECTED_OVERFIT_TARGETS[0][1], ur._PROTECTED_OVERFIT_TARGETS[1][1]
    results = ur._prune_protected_data_versions(apply=True, now=NOW)
    assert len(results) == 2, "两个目标各跑一轮"
    # ext: 列举 3, 删 1(b); plain: 列举 5, 删 2(d/e), 其余按三类保留
    assert results[0]["listed"] == 3 and results[0]["delete_count"] == 1
    assert results[0]["keep"] == {"latest": 1, "in_window": 0, "journal": 1}
    assert results[1]["listed"] == 5 and results[1]["delete_count"] == 2
    assert results[1]["keep"] == {"latest": 1, "in_window": 1, "journal": 0}
    assert results[1]["unrecognized_kept"] == 1, "形态异常(not-a-sha)必须保底不删"
    assert all(r["deleted"] == r["delete_count"] and r["recheck_ok"] is True for r in results)
    assert fake.done == {f"{ext_prefix}{'b' * 64}", f"{plain_prefix}{'d' * 64}",
                         f"{plain_prefix}{'e' * 64}"}, \
        "只允许删非最新非窗口非引用旧版, 绝不跨目标互删"


# ── ③a dry-run 零删除 ───────────────────────────────────────────────────────
def test_data_prune_dry_run_zero_deletes(monkeypatch, capsys):
    objs, journal = _target_fixture()
    fake = _mount_data(monkeypatch, objs, journal)
    results = ur._prune_protected_data_versions(apply=False, now=NOW)
    assert sum(r["delete_count"] for r in results) == 3
    assert all(r["deleted"] == 0 for r in results)
    assert fake.calls == [], "dry-run 绝不能发任何真实请求"
    out = capsys.readouterr().out
    assert "DRY-RUN" in out and "将删" in out
    assert "[protected-data-prune:overfit_monitor_ext.json]" in out, "日志须带 scope 可观测标识"


# ── ③b --expect 合计计数闸门 ─────────────────────────────────────────────────
def test_data_prune_expect_gate_combined(monkeypatch):
    objs, journal = _target_fixture()
    fake = _mount_data(monkeypatch, objs, journal)
    # 合计 = 3: 闸门命中, 两目标都真删
    results = ur._prune_protected_data_versions(apply=True, expect=3, now=NOW)
    assert sum(r["deleted"] for r in results) == 3


def test_data_prune_expect_mismatch_zero_deletes(monkeypatch):
    objs, journal = _target_fixture()
    fake = _mount_data(monkeypatch, objs, journal)
    with pytest.raises(RuntimeError, match="计数闸门"):
        ur._prune_protected_data_versions(apply=True, expect=2, now=NOW)
    assert fake.calls == [], "expect 不符必须整轮零删除(先 dry-run 汇总对闸门, 不发任何删除请求)"


# ── ④ cmd_upload_db 挂载(源码形状断言, 对齐 nav 用例风格) ────────────────────
def test_cmd_upload_db_mounts_data_prune_after_prune_r2_backup():
    src = inspect.getsource(ur.cmd_upload_db)
    i_prune_backup = src.index("_prune_r2_backup(")
    i_data_prune = src.index("_prune_protected_data_versions(apply=True)")
    assert i_data_prune > i_prune_backup, "自动清理必须挂在 _prune_r2_backup 之后(备份收尾)"
    assert "R2_PROTECTED_DATA_PRUNE: " in src, "清理失败必须打 R2_PROTECTED_DATA_PRUNE 警告前缀"
    assert "except Exception" in src, "自动清理必须 try/except 包住(不改备份 rc)"
    assert "R2_PROTECTED_PRUNE_DISABLE" in src, "必须支持 env 关闭自动清理(与 nav 同开关)"


# ── ⑤ CLI --scope ───────────────────────────────────────────────────────────
def _mount_cli(monkeypatch, objs, journal):
    fake = _DeleteRecorder()
    seen = []

    def fake_list(prefix, bucket=None):
        seen.append(prefix)
        return [o for o in objs if o["key"].startswith(prefix) and o["key"] not in fake.done]

    monkeypatch.setattr(ur, "_list_objects", fake_list)
    monkeypatch.setattr(ur, "_protected_journal_backup_keys", lambda root=None: (set(journal), 0))
    monkeypatch.setattr(ur, "s3_request", fake)
    return fake, seen


def _cli_fixture():
    objs, journal = _target_fixture()
    # 加 nav 侧对象: 默认 scope=nav 时应只碰 nav 前缀
    nav_objs = [
        _obj(f"{ur._PROTECTED_NAV_PREFIX}20261201.json/{'2' * 64}", days_ago=10),
        _obj(f"{ur._PROTECTED_NAV_PREFIX}20261201.json/{'3' * 64}", days_ago=2),
    ]
    return objs + nav_objs, journal


def test_cli_default_scope_is_nav(monkeypatch, capsys):
    objs, journal = _cli_fixture()
    fake, seen = _mount_cli(monkeypatch, objs, journal)
    monkeypatch.setattr(sys, "argv",
                        ["upload_r2.py", "prune-protected-versions"])
    ur.cmd_prune_protected_versions()
    assert seen == [ur._PROTECTED_NAV_PREFIX], "默认 scope=nav, 向后兼容只碰 nav 前缀"
    assert all(k.startswith(ur._PROTECTED_NAV_PREFIX) for k in fake.done)
    out = capsys.readouterr().out
    assert "[protected-nav-prune]" in out and "protected-data-prune" not in out


def test_cli_scope_data_only_touches_data_prefixes(monkeypatch, capsys):
    objs, journal = _cli_fixture()
    fake, seen = _mount_cli(monkeypatch, objs, journal)
    monkeypatch.setattr(sys, "argv",
                        ["upload_r2.py", "prune-protected-versions", "--scope", "data"])
    ur.cmd_prune_protected_versions()
    assert ur._PROTECTED_NAV_PREFIX not in seen, "--scope data 不得碰 nav 前缀"
    assert {p for p in seen} == {t[1] for t in ur._PROTECTED_OVERFIT_TARGETS}
    out = capsys.readouterr().out
    assert out.count("DRY-RUN") == 2, "默认 dry-run, 两目标各一行汇总"
    assert "[protected-data-prune:overfit_monitor_ext.json]" in out


def test_cli_scope_all_runs_both(monkeypatch):
    objs, journal = _cli_fixture()
    fake, seen = _mount_cli(monkeypatch, objs, journal)
    monkeypatch.setattr(sys, "argv",
                        ["upload_r2.py", "prune-protected-versions", "--scope", "all", "--yes"])
    ur.cmd_prune_protected_versions()
    assert ur._PROTECTED_NAV_PREFIX in seen, "--scope all 必须包含 nav"
    assert {t[1] for t in ur._PROTECTED_OVERFIT_TARGETS} <= set(seen), "--scope all 必须包含两数据键"
    nav_deleted = {k for k in fake.done if k.startswith(ur._PROTECTED_NAV_PREFIX)}
    assert nav_deleted, "nav 侧确有旧版被删(判别力: 不是只列举零动作)"


def test_cli_scope_all_rejects_expect(monkeypatch, capsys):
    objs, journal = _cli_fixture()
    fake, seen = _mount_cli(monkeypatch, objs, journal)
    monkeypatch.setattr(sys, "argv",
                        ["upload_r2.py", "prune-protected-versions",
                         "--scope", "all", "--expect", "5"])
    with pytest.raises(SystemExit) as excinfo:
        ur.cmd_prune_protected_versions()
    assert seen == [] and fake.calls == [], "--scope all + --expect 必须在动手前拒绝"
    assert "互斥" in str(excinfo.value), f"拒绝理由须写明互斥: {excinfo.value}"


# ── ⑥ nav 薄包装行为不变 ─────────────────────────────────────────────────────
def test_nav_wrapper_behavior_unchanged(monkeypatch, capsys):
    objs = [
        _obj(f"{ur._PROTECTED_NAV_PREFIX}20261201.json/{'a' * 64}", days_ago=10),
        _obj(f"{ur._PROTECTED_NAV_PREFIX}20261201.json/{'2' * 64}", days_ago=2),
    ]
    fake, seen = _mount_cli(monkeypatch, objs, set())
    res = ur._prune_protected_nav_versions(apply=True, now=NOW)
    assert res["delete_count"] == 1 and res["deleted"] == 1 and res["recheck_ok"] is True
    assert seen == [ur._PROTECTED_NAV_PREFIX, ur._PROTECTED_NAV_PREFIX], \
        "apply 后复查再列举一次(同首版语义)"
    out = capsys.readouterr().out
    assert "[protected-nav-prune]" in out, "nav 日志 tag 必须逐字保持(现有监控/用法兼容)"


# ══════════════════════ B. public_fund staging 三态 ══════════════════════
class StagingAwareServer(FakeMultipartServer):
    """在 FakeMultipartServer 上加「对象级 DELETE」语义(S3 删对象: 无 uploadId, 期望 204):
    可模拟删除失败(非 204)与删除异常。基类原 DELETE 分支只处理 upload 级删除。"""

    def __init__(self):
        super().__init__()
        self.staging_delete_status = 204   # 非 204 模拟删除失败
        self.staging_delete_exc = None    # 非 None 模拟删除抛异常
        self.object_deletes = []          # [(bucket, key)] 对象级 DELETE 记录

    def __call__(self, method, key, payload=b"", query="", bucket=None, **kw):
        if method == "DELETE" and "uploadId=" not in (query or ""):
            self.object_deletes.append((bucket, key))
            if self.staging_delete_exc is not None:
                raise self.staging_delete_exc
            if self.staging_delete_status not in (200, 204):
                return self.staging_delete_status, b"<Error><Code>AccessDenied</Code></Error>"
            self.objects.pop((bucket, key), None)
            self.meta.pop((bucket, key), None)
            return 204, b""
        return super().__call__(method, key, payload, query, bucket, **kw)


def _pfdb_env(tmp_path, monkeypatch, server):
    """与 alertfix 测试同款生产路径环境: 真库 + 真 multipart + receipt 来源证明。"""
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    _make_pf_db(data / "public_fund.db", rows=60)
    monkeypatch.setenv("REPO", str(tmp_path))
    monkeypatch.setenv("R2_PFDB_UPLOAD_RETRY_BACKOFF", "0")
    monkeypatch.setattr(ur, "_MULTIPART_PART_SIZE", 4096)
    monkeypatch.setattr(ur, "_MULTIPART_THRESHOLD", 1)
    monkeypatch.setattr(ur, "_maybe_upload_weekly_file", lambda *a, **k: None)
    monkeypatch.setattr(ur, "_maybe_upload_monthly_file", lambda *a, **k: None)
    monkeypatch.setattr(ur, "s3_request", server)


def _staging_deletes(server):
    return [k for b, k in server.object_deletes if k == ur._PFDB_STAGING_KEY]


# ── ⑦a 成功: 上传+复制+proof 通过 → DELETE staging 且备份成功 ────────────────
def test_staging_deleted_after_success(tmp_path, monkeypatch, capsys):
    server = StagingAwareServer()
    _pfdb_env(tmp_path, monkeypatch, server)
    receipt = _receipt("run-staging-ok")
    ok = ur._backup_public_fund_db(tmp_path / "data", tmp_path, "20261207", receipt=receipt)
    assert ok is True, "日 key 落地+proof 复核通过 ⇒ 备份成功"
    # 复制确实发生(同桶服务端复制 staging -> 日 key)
    copies = server.copies()
    assert len(copies) == 1 and copies[0]["key"] == "backup/public_fund_20261207.db.gz", copies
    # 成功后对 staging 发 DELETE, 且对象真被删掉
    assert _staging_deletes(server) == [ur._PFDB_STAGING_KEY], \
        "成功路径必须恰好对 staging 发一次对象级 DELETE"
    assert (ur.BACKUP_BUCKET, ur._PFDB_STAGING_KEY) not in server.objects, "staging 对象应已消失"
    out = capsys.readouterr().out
    assert "staging 清理" in out and "释放" in out, "删除成功必须打印一行(含字节)"


# ── ⑦b 上传失败 → 绝不删 staging ─────────────────────────────────────────────
def test_staging_kept_on_upload_failure(tmp_path, monkeypatch):
    server = StagingAwareServer()
    _pfdb_env(tmp_path, monkeypatch, server)
    server.fail_parts = {2}
    ok = ur._backup_public_fund_db(tmp_path / "data", tmp_path, "20261207")
    assert ok is False, "分片失败 ⇒ 备份失败"
    assert _staging_deletes(server) == [], "失败路径绝不 DELETE staging(保留跨晚续传)"
    assert (ur.BACKUP_BUCKET, ur._PFDB_STAGING_KEY) in server.objects or not server.objects, \
        "未完成时 staging 对象不存在也绝不发删(此处 multipart 未 complete, 对象未落地)"


# ── ⑦c 复制失败 + 回退直传失败 → 绝不删 staging ──────────────────────────────
def test_staging_kept_on_copy_and_fallback_failure(tmp_path, monkeypatch):
    server = StagingAwareServer()
    _pfdb_env(tmp_path, monkeypatch, server)
    real_upload = ur._upload_file_to_key

    def fake_upload(key, *a, **k):
        if key == ur._PFDB_STAGING_KEY:
            return real_upload(key, *a, **k)   # staging 上传照常成功
        return 500, "sim: 回退直传失败".encode("utf-8")

    monkeypatch.setattr(ur, "_copy_staging_to_day_key",
                        lambda key, source: (False, "sim: 服务端复制失败"))
    monkeypatch.setattr(ur, "_upload_file_to_key", fake_upload)
    ok = ur._backup_public_fund_db(tmp_path / "data", tmp_path, "20261207")
    assert ok is False, "复制失败 + 回退直传失败 ⇒ 备份失败"
    assert _staging_deletes(server) == [], "中止路径绝不 DELETE staging(保留跨晚续传)"
    assert (ur.BACKUP_BUCKET, ur._PFDB_STAGING_KEY) in server.objects, \
        "staging 已传成(未删), 下一晚可续传"


# ── ⑦d 删除返回非 204 → 备份仍成功、只警告 ──────────────────────────────────
def test_staging_delete_non_204_backup_still_ok(tmp_path, monkeypatch, capsys):
    server = StagingAwareServer()
    server.staging_delete_status = 403
    _pfdb_env(tmp_path, monkeypatch, server)
    ok = ur._backup_public_fund_db(tmp_path / "data", tmp_path, "20261207")
    assert ok is True, "staging 删除失败不得判备份失败(残留=旧现状)"
    assert _staging_deletes(server) == [ur._PFDB_STAGING_KEY], "删除请求确实发出"
    out = capsys.readouterr().out
    assert "staging 清理失败" in out and "不判备份失败" in out


# ── ⑦e 删除抛异常 → 备份仍成功、只警告 ──────────────────────────────────────
def test_staging_delete_exception_backup_still_ok(tmp_path, monkeypatch, capsys):
    server = StagingAwareServer()
    server.staging_delete_exc = OSError("sim: connection reset")
    _pfdb_env(tmp_path, monkeypatch, server)
    ok = ur._backup_public_fund_db(tmp_path / "data", tmp_path, "20261207")
    assert ok is True, "staging 清理异常不得拖垮备份成功语义"
    out = capsys.readouterr().out
    assert "staging 清理异常" in out and "不判备份失败" in out


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
