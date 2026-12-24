# -*- coding: utf-8 -*-
"""R2 备份桶压容量(2026-12-07 用户拍板)自测。

背景(审计 /tmp/r2-backup-bucket-audit-20261207.md): 备份桶 signal-backup2 51.01GB,
protected-versions 18.0GiB 里 99.7% 是 nav_bucket 逐日旧版快照(无 prune 无 lifecycle)。
用户拍板: 严格压到 10G / nav_bucket 保护窗口 1 天 / DB 激进档 / pre-upload 2 天
(2026-12-24 #429 D1 再收紧为 1 天, 见 §① 断言)。

覆盖:
  ① 常量即拍板: pre-upload 7→2 / 小库 14/28/365→4/7/90 / public_fund 7/28/180→2/7/30
     (2026-12-09 日备再 2→1; 2026-12-17 #395 小库月备再 90→30, 现 4/7/30) / nav_bucket 窗口 1 天;
  ② cmd_upload_db 用新窗口调 _prune_r2_backup(小库 4/7/90 + per_name map);
  ③ _prune_protected_nav_versions 保留集三类(最新一版/窗口内/journal 引用)+ 其余删;
  ④ dry-run 零删除 / --expect 不符整轮零删 / 删后复查不一致 loud raise;
  ⑤ 非 nav 前缀(同桶其它 protected-versions)零动作 + 白名单二次断言;
  ⑥ journal 读取器(root/*.json 排除 gc-manifest.json + history/*.json + 不可读计数);
  ⑦ _list_objects XML 解析(带/不带 namespace、分页续页)与 _parse_s3_datetime 两形态;
  ⑧ _delete_objects_batch 分批(≤1000)+ Content-MD5 必带 + 逐对象 <Error> loud raise;
  ⑨ cmd_upload_fund_nav 尾部自动挂载(失败列表清理之后 / DISABLE env 开关 / try 包住不改 nav rc);
  ⑩ dispatch 挂了 prune-protected-versions 命令。

零网络 / 零外发: 全部 s3_request/_list_objects/_protected_journal_backup_keys 打桩,
绝不触碰真实 R2 对象(§25 删除前必备份——本测试本身也不做任何真删)。
"""
from __future__ import annotations

import base64
import hashlib
import inspect
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import upload_r2 as ur  # noqa: E402

NOW = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)


def _obj(key, days_ago, size=1000):
    return {"key": key, "size": size,
            "last_modified": NOW - timedelta(days=days_ago)}


def _nav_key(fname, sha):
    # 与生产同构: protected-versions/v1/<BUCKET>/nav_bucket/<xx>.json/<sha256 64hex>
    return f"{ur._PROTECTED_NAV_PREFIX}{fname}/{sha}"


# ── ① 常量即拍板(新窗口逐字断言) ────────────────────────────────────────────
def test_constants_new_windows():
    assert ur._PREUPLOAD_RETENTION_DAYS == 1, \
        "pre-upload 保留期应为 1 天(2026-12-24 #429 D1 由 2 收紧)"
    assert ur._PUBLIC_FUND_RETENTION_DAYS == {
        "backup/": {"public_fund": 1},
        "weekly/": {"public_fund": 7},
        "monthly/": {"public_fund": 30},
    }, "public_fund 保留期应为 1/7/30(日备 2026-12-09 拍板再 2→1)"
    assert ur._PROTECTED_NAV_PRUNE_WINDOW_DAYS == 1, "nav_bucket 旧版窗口应为 1 天(2026-12-07 拍板)"
    # 前缀常量必须随 BUCKET 走(conftest shim 下 = ci-shim-test)
    assert ur._PROTECTED_NAV_PREFIX == f"protected-versions/v1/{ur.BUCKET}/nav_bucket/"


# ── ② cmd_upload_db 调用面: 小库 4/7/30(#395) + per_name map(源码形状断言) ────
def test_cmd_upload_db_uses_new_windows():
    src = inspect.getsource(ur.cmd_upload_db)
    m = re.search(r"_prune_r2_backup\(([^)]*)\)", src, re.S)
    assert m, "cmd_upload_db 里找不到 _prune_r2_backup 调用"
    call = m.group(1)
    # #393(2026-12-17): 硬编码天数改为顶部参数区常量引用(单一事实源), 守卫同步改判
    # 「调用接常量 + 常量值即拍板」双条件, 不再锚字面量天数。
    assert "keep_days=R2_BACKUP_KEEP_DAYS" in call \
        and "weekly_days=R2_BACKUP_WEEKLY_DAYS" in call \
        and "monthly_days=R2_BACKUP_MONTHLY_DAYS" in call, \
        f"小库窗口应接 #393 参数区常量, 实际: {call}"
    assert "per_name_days=_PUBLIC_FUND_RETENTION_DAYS" in call, "per_name map 必须接常量"
    # 常量值 = 2026-12-07 拍板(小库 4/7/90)+ 2026-12-17 #395 拍板(月备 90→30)⇒ 4/7/30
    assert ur.R2_BACKUP_KEEP_DAYS == 4 and ur.R2_BACKUP_WEEKLY_DAYS == 7 \
        and ur.R2_BACKUP_MONTHLY_DAYS == 30, "小库窗口应为 4/7/30(#395 月备缩短)"


# ── 公共桩: 冻结时间的对象集 ────────────────────────────────────────────────
def _fixture_objects():
    """九对象假集合, 覆盖保留三类(各自独立触发, 不被 latest 顺带遮蔽)+ 删除 + 形态异常。

    同原始 key(=key 去掉 sha 段)多版本才谈得上「非最新」; 单版本 key 自身即最新,
    永远走 latest 保留。所以 in_window / journal 两类必须配一个更新的兄弟版本:
      kA_old(10d) → 删(兄弟 kA_new 更新)
      kA_new(2d)  → 留 latest(超 1 天窗但最新)
      kB_inwin(0.5d) → 留 in_window(窗口内, 兄弟 kB_new 更新)
      kB_new(0.25d)  → 留 latest
      kC_jrnl(5d) → 留 journal(超窗非最新, journal 引用救回)
      kC_new(2d)  → 留 latest
      kD_old(3d)  → 删(兄弟 kD_new 更新且无引用)
      kD_new(2.5d) → 留 latest
      kX → 非 nav 前缀(同桶 overfit/CRITICAL 形态), 形态异常保底零动作
    """
    objs = [
        _obj(_nav_key("20261127.json", "a" * 64), days_ago=10),
        _obj(_nav_key("20261127.json", "b" * 64), days_ago=2),
        _obj(_nav_key("20261128.json", "c" * 64), days_ago=0.5),
        _obj(_nav_key("20261128.json", "1" * 64), days_ago=0.25),
        _obj(_nav_key("20261201.json", "d" * 64), days_ago=5),
        _obj(_nav_key("20261201.json", "2" * 64), days_ago=2),
        _obj(_nav_key("20261202.json", "e" * 64), days_ago=3),
        _obj(_nav_key("20261202.json", "f" * 64), days_ago=2.5),
        {"key": f"protected-versions/v1/{ur.BUCKET}/overview.json/" + "0" * 64,
         "size": 999, "last_modified": NOW - timedelta(days=400)},
    ]
    journal = {_nav_key("20261201.json", "d" * 64)}
    return objs, journal


class FakeDelete:
    """s3_request 替身: 只接受 DeleteObjects(POST ?delete= + Content-MD5)。

    done=已「删」key 集(供状态化 relist 用); error_keys=要模拟逐对象失败的 key
    (响应给 <Error> 而非 <Deleted>)。
    """

    def __init__(self, error_keys=()):
        self.error_keys = set(error_keys)
        self.done = set()
        self.calls = []

    def __call__(self, method, key, payload=b"", query="", bucket=None,
                 content_type="", extra_headers=None, **kw):
        self.calls.append({"method": method, "query": query,
                           "extra_headers": dict(extra_headers or {}), "payload": payload})
        assert method == "POST" and query == "delete=", f"应为 DeleteObjects: {method} {query}"
        assert extra_headers and extra_headers.get("content-md5"), "Content-MD5 必带(S3 协议要求)"
        body = payload.decode("utf-8")
        keys = re.findall(r"<Key>([^<]+)</Key>", body)
        for k in keys:
            self.done.add(k)
        parts = []
        for k in keys:
            if k in self.error_keys:
                parts.append(f"<Error><Key>{k}</Key><Code>AccessDenied</Code>"
                             f"<Message>sim</Message></Error>")
            else:
                parts.append("<Deleted/>")
        return 200, (f"<DeleteResult>{''.join(parts)}</DeleteResult>").encode("utf-8")


def _mount(monkeypatch, objs, journal, error_keys=(), stateful=True):
    """挂桩; stateful=True 时 relist 排除已删 key(模拟删除真生效)。"""
    fake = FakeDelete(error_keys=error_keys)

    def fake_list(prefix, bucket=None):
        if stateful:
            return [o for o in objs if o["key"] not in fake.done]
        return list(objs)

    monkeypatch.setattr(ur, "_list_objects", fake_list)
    monkeypatch.setattr(ur, "_protected_journal_backup_keys",
                        lambda root=None: (set(journal), 0))
    monkeypatch.setattr(ur, "s3_request", fake)
    return fake


# ── ③ 保留三类 + 其余删 ─────────────────────────────────────────────────────
def test_prune_protected_nav_keep_three_delete_two(monkeypatch):
    objs, journal = _fixture_objects()
    fake = _mount(monkeypatch, objs, journal)
    res = ur._prune_protected_nav_versions(apply=True, now=NOW)
    assert res["listed"] == 9
    assert res["keep"] == {"latest": 4, "in_window": 1, "journal": 1}
    assert res["unrecognized_kept"] == 1
    assert res["delete_count"] == 2 and res["deleted"] == 2 and res["recheck_ok"] is True
    assert fake.done == {_nav_key("20261127.json", "a" * 64),
                         _nav_key("20261202.json", "e" * 64)}, \
        "只允许删两个非最新非窗口非引用旧版"
    # 将删字节 = 两个旧版 size 之和
    assert res["delete_bytes"] == 2000


# ── ④a dry-run 零删除 ───────────────────────────────────────────────────────
def test_prune_protected_dry_run_zero_deletes(monkeypatch, capsys):
    objs, journal = _fixture_objects()
    fake = _mount(monkeypatch, objs, journal)
    res = ur._prune_protected_nav_versions(apply=False, now=NOW)
    assert res["delete_count"] == 2 and res["deleted"] == 0
    assert fake.calls == [], "dry-run 绝不能发任何真实请求"
    out = capsys.readouterr().out
    assert "DRY-RUN" in out and "将删" in out


# ── ④b --expect 不符 → 整轮零删除 ────────────────────────────────────────────
def test_prune_protected_expect_mismatch_aborts(monkeypatch):
    objs, journal = _fixture_objects()
    fake = _mount(monkeypatch, objs, journal)
    with pytest.raises(RuntimeError, match="计数闸门"):
        ur._prune_protected_nav_versions(apply=True, expect=5, now=NOW)
    assert fake.calls == [], "expect 不符必须整轮零删除(不发任何删除请求)"


# ── ④c 删后复查不一致 → loud raise(不静默) ───────────────────────────────────
def test_prune_protected_recheck_mismatch_raises(monkeypatch):
    objs, journal = _fixture_objects()
    # stateful=False: relist 恒返回完整列表(模拟删除没生效/列举漂移) ⇒ 复查必不一致
    fake = _mount(monkeypatch, objs, journal, stateful=False)
    with pytest.raises(RuntimeError, match="复查不一致"):
        ur._prune_protected_nav_versions(apply=True, now=NOW)
    assert len(fake.calls) >= 1, "删除请求已发出(复查在删之后), 但必须 loud 报不一致"


# ── ④d 删除逐对象 <Error> → loud raise(不静默吞) ─────────────────────────────
def test_prune_protected_delete_object_errors_raise(monkeypatch):
    objs, journal = _fixture_objects()
    bad = _nav_key("20261127.json", "a" * 64)
    fake = _mount(monkeypatch, objs, journal, error_keys={bad})
    with pytest.raises(RuntimeError, match="逐对象错误"):
        ur._prune_protected_nav_versions(apply=True, now=NOW)
    assert bad in fake.done, "失败 key 也应已送删(响应级逐对象报错)"


# ── ⑤ 非 nav 前缀零动作(白名单保底) ──────────────────────────────────────────
def test_prune_non_nav_prefix_zero_action(monkeypatch):
    non_nav = [
        {"key": f"protected-versions/v1/{ur.BUCKET}/overview.json/" + "0" * 64,
         "size": 1, "last_modified": NOW - timedelta(days=400)},
        {"key": "protected-versions/v1/other-bucket/nav_bucket/x.json/notsha",
         "size": 1, "last_modified": NOW - timedelta(days=400)},
        {"key": "backup/sentiment_20200101.db.gz",
         "size": 1, "last_modified": NOW - timedelta(days=400)},
    ]
    seen_prefix = []
    monkeypatch.setattr(ur, "_list_objects",
                        lambda prefix, bucket=None: seen_prefix.append(prefix) or list(non_nav))
    fake = FakeDelete([])
    monkeypatch.setattr(ur, "_protected_journal_backup_keys", lambda root=None: (set(), 0))
    monkeypatch.setattr(ur, "s3_request", fake)
    res = ur._prune_protected_nav_versions(apply=True, now=NOW)
    assert seen_prefix == [ur._PROTECTED_NAV_PREFIX], "只允许列举 nav_bucket 前缀"
    assert res["delete_count"] == 0 and res["unrecognized_kept"] == 3
    assert res["deleted"] == 0 and res["recheck_ok"] is True
    assert fake.calls == [], "非 nav 对象零删除请求"


# ── ⑥ journal 读取器(tmp 目录真文件) ────────────────────────────────────────
def test_protected_journal_backup_keys_reader(tmp_path):
    (tmp_path / "cur.json").write_text(
        json.dumps({"backup_key": _nav_key("20261201.json", "d" * 64)}), encoding="utf-8")
    hist = tmp_path / "history"
    hist.mkdir()
    (hist / "h1.json").write_text(
        json.dumps({"backup_key": _nav_key("20261127.json", "a" * 64)}), encoding="utf-8")
    # gc-manifest.json 必须排除(即便里面引用了该删的 key 也不构成保留依据)
    (tmp_path / "gc-manifest.json").write_text(
        json.dumps({"backup_key": _nav_key("20261202.json", "e" * 64)}), encoding="utf-8")
    (tmp_path / "bad.json").write_text("{not-json", encoding="utf-8")
    keys, unreadable = ur._protected_journal_backup_keys(root=tmp_path)
    assert keys == {_nav_key("20261201.json", "d" * 64),
                    _nav_key("20261127.json", "a" * 64)}
    assert unreadable == 1, "坏 JSON 应计入 unreadable 而不是抛异常"
    # root 不存在 → 空集不抛(prune 侧按「无引用」处理)
    keys2, unreadable2 = ur._protected_journal_backup_keys(root=tmp_path / "nowhere")
    assert keys2 == set() and unreadable2 == 0


# ── ⑦ _list_objects XML 解析 + 分页; _parse_s3_datetime ─────────────────────
def _page_xml(items, ns, truncated=False, token=None):
    nsdecl = f' xmlns="{ns}"' if ns else ""
    body = "".join(
        f"<Contents><Key>{k}</Key><Size>{s}</Size>"
        f"<LastModified>{lm}</LastModified></Contents>" for k, s, lm in items)
    tok = f"<NextContinuationToken>{token}</NextContinuationToken>" if token else ""
    body += f"<IsTruncated>{'true' if truncated else 'false'}</IsTruncated>{tok}"
    return f"<?xml version='1.0' encoding='UTF-8'?><ListBucketResult{nsdecl}>{body}</ListBucketResult>".encode("utf-8")


def test_list_objects_parses_and_paginates(monkeypatch):
    pages = [
        (200, _page_xml([("a", "5", "2026-12-06T01:02:03.000Z")], ns=None,
                        truncated=True, token="tok1")),
        (200, _page_xml([("b", "7", "2026-12-06T01:02:03Z")],
                        ns="http://s3.amazonaws.com/doc/2006-03-01/")),
    ]
    calls = []

    def fake_s3(method, key, payload=b"", query="", bucket=None, **kw):
        calls.append(query)
        return pages.pop(0)

    monkeypatch.setattr(ur, "s3_request", fake_s3)
    out = ur._list_objects("x/")
    assert [o["key"] for o in out] == ["a", "b"]
    assert out[0]["size"] == 5 and out[1]["size"] == 7
    assert out[0]["last_modified"] == datetime(2026, 12, 6, 1, 2, 3, tzinfo=timezone.utc)
    assert out[1]["last_modified"] == datetime(2026, 12, 6, 1, 2, 3, tzinfo=timezone.utc)
    assert len(calls) == 2 and "continuation-token=tok1" in calls[1], "必须用 token 续页"


def test_parse_s3_datetime_two_formats_and_invalid():
    assert ur._parse_s3_datetime("2026-12-06T01:02:03.123Z") == \
        datetime(2026, 12, 6, 1, 2, 3, 123000, tzinfo=timezone.utc)
    assert ur._parse_s3_datetime("2026-12-06T01:02:03Z") == \
        datetime(2026, 12, 6, 1, 2, 3, tzinfo=timezone.utc)
    assert ur._parse_s3_datetime("garbage") is None


# ── ⑧ _delete_objects_batch: 分批 + MD5 + 逐对象 Error loud ─────────────────
def test_delete_objects_batch_chunks_and_md5(monkeypatch):
    calls = []

    def fake_s3(method, key, payload=b"", query="", bucket=None,
                content_type="", extra_headers=None, **kw):
        calls.append((payload, extra_headers or {}))
        n = payload.decode("utf-8").count("<Object>")
        return 200, (f"<DeleteResult>{'<Deleted/>' * n}</DeleteResult>").encode("utf-8")

    monkeypatch.setattr(ur, "s3_request", fake_s3)
    keys = [f"protected-versions/v1/{ur.BUCKET}/nav_bucket/x.json/{i:064x}" for i in range(1500)]
    requested, deleted, errors = ur._delete_objects_batch(keys)
    assert (requested, deleted, errors) == (1500, 1500, [])
    assert len(calls) == 2, "1500 个 key 必须 1000+500 两批"
    for i, (payload, headers) in enumerate(calls):
        expect_n = 1000 if i == 0 else 500
        assert payload.decode("utf-8").count("<Object>") == expect_n
        assert "content-md5" in headers, "Content-MD5 必带"
        body_md5 = base64.b64encode(hashlib.md5(payload).digest()).decode("ascii")
        assert headers["content-md5"] == body_md5, "Content-MD5 必须是请求体的 MD5"


def test_delete_objects_batch_object_error_returned_and_prune_raises(monkeypatch):
    """请求级失败 raise; 逐对象 <Error> 按协议返回给调用方(prune 侧 loud raise, 见 ④d)。"""
    def fake_s3(method, key, payload=b"", query="", bucket=None, **kw):
        return 200, (b"<DeleteResult><Error><Key>k1</Key><Code>AccessDenied</Code>"
                     b"<Message>no</Message></Error></DeleteResult>")

    monkeypatch.setattr(ur, "s3_request", fake_s3)
    requested, deleted, errors = ur._delete_objects_batch(["k1"])
    assert (requested, deleted) == (1, 0)
    assert errors == [{"key": "k1", "code": "AccessDenied", "message": "no"}]


def test_delete_objects_batch_request_failure_raises(monkeypatch):
    def fake_s3(method, key, payload=b"", query="", bucket=None, **kw):
        return 500, b"boom"

    monkeypatch.setattr(ur, "s3_request", fake_s3)
    with pytest.raises(RuntimeError, match="DeleteObjects 失败"):
        ur._delete_objects_batch(["k1"])


# ── ⑨ cmd_upload_fund_nav 自动挂载(源码形状断言) ─────────────────────────────
def test_fund_nav_auto_prune_mounted_after_clear(monkeypatch):
    src = inspect.getsource(ur.cmd_upload_fund_nav)
    assert "_clear_fund_nav_failed_list()" in src, "失败列表清理必须还在"
    i_clear = src.index("_clear_fund_nav_failed_list()")
    i_prune = src.index("_prune_protected_nav_versions(apply=True)")
    assert i_prune > i_clear, "自动清理必须挂在失败列表清理成功之后(主发布已完成才清)"
    assert "R2_PROTECTED_PRUNE_DISABLE" in src, "必须支持 env 关闭自动清理"
    assert "R2_PROTECTED_PRUNE: " in src, "清理失败必须打 R2_PROTECTED_PRUNE 警告前缀"
    assert "except Exception" in src, "自动清理必须 try/except 包住(不改 nav rc)"


# ── ⑩ dispatch + usage 挂载 ─────────────────────────────────────────────────
def test_dispatch_has_prune_cmd():
    src = inspect.getsource(ur)
    assert 'cmd == "prune-protected-versions"' in src, "dispatch 必须挂 prune-protected-versions"
    assert "prune-protected-versions [--yes] [--expect N]" in src, "usage 必须列出该命令"
    # 命令持全局锁: 不得出现在锁豁免集(豁免集是无锁轻命令清单)
    m = re.search(r"_LOCK_EXEMPT\w*\s*=\s*[\[{](.*?)[\]}]", src, re.S)
    if m:
        assert "prune-protected-versions" not in m.group(1), \
            "prune 命令必须持全局锁(不进锁豁免集)"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
