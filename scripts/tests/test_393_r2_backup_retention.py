# -*- coding: utf-8 -*-
"""#393(2026-12-17)signal-backup2 保留规则单测: 删除防护 + 失败告警 + 参数集中。

背景: 治「只进不出」。2026-12-07/12-09 已 merge 的收紧(4/1/7/30 + pre-upload 2 天;
2026-12-24 #429 D1 再收 pre-upload 2→1、state 14→7)缺三样:
  ①删除失败全静默(_prune_layer 仅 print ⚠ / _prune_pre_upload 吞异常且不查 DELETE 状态码);
  ②无异常量中止(单轮误判可整层删光);
  ③无白名单对账; ④参数散落硬编码。#393 补齐并集中到顶部参数区。

覆盖(派单验收四场景 + F1/F2 返修 + 回归):
  ①到期删 / 未到期留(_prune_layer + _prune_pre_upload + _prune_state_captures, now 注入冻结运行日);
  ②删除失败告警(notify 打桩先证生效; 非 204 不计成功);
  ③异常量中止(F1 返修按层校准: pre-upload 实测日峰值 4244 正常删 / 6001 中止,
    backup 层 600>500 缺省上限中止);
  ④底线对账(F2 返修独立构造: pre-upload/state 窗口配负 ⇒ 当日 key 落进待删集 → 整轮中止
    + 告警——生产可达构造; 守卫最新一份仍保留; 单元级交集行为验证);
  ⑤参数集中即拍板(常量值 + 按层上限 map + cmd_upload_db 接常量形状,
    详见 test_r2_capacity_slim_20261207.py ②);
  ⑥dedup 抑制路径(check_dedup=False 不重复发)。

零网络 / 零外发: s3_request / _list_keys 全打桩, notify 三函数打桩(§18 L48 /
memory notify-script-selftest-must-stub), 不碰真实 R2 / 不发真告警。
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

import upload_r2 as ur  # noqa: E402
import notify  # noqa: E402

# 冻结运行日(L51: 被测函数内部取 now, 用例必须注入, 禁写死「今天」)
NOW = datetime(2026, 12, 17, 3, 0, 0)
TEST_BUCKET = "test-bucket-393"


class _NotifyLog:
    """notify 打桩: 记录三函数调用(先证打桩生效 = checked 有记录)。

    check_dedup 真实语义(notify.py:2697): True=键在去重窗内(已发过, 抑制重复);
    False=窗外(可以发)。故 suppressed=True 表示「窗内抑制」。"""

    def __init__(self, suppressed=False):
        self.suppressed = suppressed  # check_dedup 返回值(True=窗内抑制)
        self.sent = []                 # (subject, severe, body)
        self.checked = []              # (key, window)
        self.updated = []

    def check_dedup(self, key, window):
        self.checked.append((key, window))
        return self.suppressed

    def update_dedup(self, key):
        self.updated.append(key)

    def send(self, subject, body, severe=False, **kw):
        self.sent.append((subject, severe, body))


@pytest.fixture
def nlog(monkeypatch):
    log = _NotifyLog(suppressed=False)  # 默认窗外=可发
    monkeypatch.setattr(notify, "send", log.send)
    monkeypatch.setattr(notify, "check_dedup", log.check_dedup)
    monkeypatch.setattr(notify, "update_dedup", log.update_dedup)
    return log


def _mk_s3(monkeypatch, status=204):
    """s3_request 打桩: 只关心 DELETE, 记录调用返回固定 status。"""
    calls = []

    def fake_s3(method, key, *a, **kw):
        calls.append((method, key))
        return status, b""

    monkeypatch.setattr(ur, "s3_request", fake_s3)
    return calls


# ── ① 参数集中即拍板(2026-12-07/12-09 已拍板值, #393 集中不动值) ──────────────
def test_params_centered_values():
    assert ur.R2_BACKUP_KEEP_DAYS == 4, "小库日备 4 天(2026-12-07 拍板)"
    assert ur.R2_BACKUP_WEEKLY_DAYS == 7, "周备 7 天"
    assert ur.R2_BACKUP_MONTHLY_DAYS == 30, "月备 30 天(2026-12-17 #395 拍板由 90 缩短)"
    assert ur.R2_STATE_CAPTURE_KEEP_DAYS == 7, "state 集合 7 天(2026-12-24 #429 D1 由 14 收紧)"
    assert ur._PREUPLOAD_RETENTION_DAYS == 1, "pre-upload 1 天(2026-12-24 #429 D1 由 2 收紧)"
    assert ur.R2_PRUNE_MAX_DELETE_PER_ROUND == 500, "单轮删除缺省上限 500(#393 约束5)"
    # F1 返修: pre-upload 按层独立上限(2026-12-17 生产桶实测日滑出 3834/4244, 6000=峰值×1.4)
    assert ur.R2_PRUNE_MAX_DELETE_PER_LAYER == {"pre-upload/": 6000}, \
        "pre-upload 单独 6000(实测日峰值 4244 留 40% 余量), 其余层走缺省 500"
    assert ur._PUBLIC_FUND_RETENTION_DAYS == {
        "backup/": {"public_fund": 1},
        "weekly/": {"public_fund": 7},
        "monthly/": {"public_fund": 30},
    }, "public_fund 1/7/30(日备 2026-12-09 由 2→1)"


# ── ② _prune_layer: 到期删 / 未到期留 / 守卫最新保留 ─────────────────────────
def test_prune_layer_deletes_stale_keeps_fresh(monkeypatch, nlog):
    keys = [
        f"backup/sentiment_{(NOW - timedelta(days=1)).strftime('%Y%m%d')}.db.gz",   # 窗口内 留
        f"backup/sentiment_{(NOW - timedelta(days=3)).strftime('%Y%m%d')}.db.gz",   # 窗口内 留
        f"backup/sentiment_{(NOW - timedelta(days=5)).strftime('%Y%m%d')}.db.gz",   # 超 4 天 删
        f"backup/sentiment_{(NOW - timedelta(days=9)).strftime('%Y%m%d')}.db.gz",   # 超 4 天 删
    ]
    monkeypatch.setattr(ur, "_list_keys", lambda prefix, bucket=None: list(keys))
    calls = _mk_s3(monkeypatch)
    deleted = ur._prune_layer("backup/", 4, bucket=TEST_BUCKET, now=NOW)
    assert deleted == 2, f"应删 2 个超期 key, 实删 {deleted}"
    assert [c[1] for c in calls] == keys[2:], "只删超期 key, 窗口内不删"
    assert not nlog.sent, "全部成功不应告警"
    # 打桩生效自证: 告警路径没走, 但后面用例覆盖; 此处证明 s3 打桩生效靠 calls 非空
    assert calls, "s3_request 打桩生效自证"


def test_prune_layer_guard_keeps_latest_even_stale(monkeypatch, nlog):
    """回归(2026-12-09 reviewer B2): 唯一一份超期 key 守卫保留, 不删成 0 份。"""
    only_key = f"backup/sentiment_{(NOW - timedelta(days=9)).strftime('%Y%m%d')}.db.gz"
    monkeypatch.setattr(ur, "_list_keys", lambda prefix, bucket=None: [only_key])
    calls = _mk_s3(monkeypatch)
    deleted = ur._prune_layer("backup/", 4, bucket=TEST_BUCKET, now=NOW)
    assert deleted == 0 and not calls, "唯一超期 key 应被守卫保留"


# ── ③ 删除失败告警(约束3: 失败=告警不静默) ─────────────────────────────────
def test_prune_layer_delete_fail_alerts(monkeypatch, nlog):
    keys = [f"backup/sentiment_{(NOW - timedelta(days=d)).strftime('%Y%m%d')}.db.gz"
            for d in (1, 5, 9)]  # 1 天=窗口内留; 5/9 天=超期(最新是 1 天那份, 不触发守卫)
    monkeypatch.setattr(ur, "_list_keys", lambda prefix, bucket=None: list(keys))
    calls = _mk_s3(monkeypatch, status=403)  # DELETE 全部失败
    deleted = ur._prune_layer("backup/", 4, bucket=TEST_BUCKET, now=NOW)
    assert deleted == 0, "失败不计入 deleted(#393 前假计数已根治)"
    assert len(calls) == 2, "两个超期 key 都尝试过删除"
    assert nlog.checked and nlog.checked[0] == (f"r2_prune_{TEST_BUCKET}_backup/", 21600), \
        "stable dedup key(对象标识入键, L60) + 6h 窗"
    assert len(nlog.sent) == 1 and nlog.sent[0][1] is True, "severe 告警恰好一条"


def test_notify_dedup_suppresses_repeat(monkeypatch):
    """check_dedup=True(窗内已发过)⇒ 不重复 send, update_dedup 不再调用。"""
    log = _NotifyLog(suppressed=True)
    monkeypatch.setattr(notify, "send", log.send)
    monkeypatch.setattr(notify, "check_dedup", log.check_dedup)
    monkeypatch.setattr(notify, "update_dedup", log.update_dedup)
    ur._notify_prune_alert(TEST_BUCKET, "backup/", "delete-failed", "2/2 删除失败", sample=["k1"])
    assert not log.sent, "dedup 窗内应抑制重复告警"
    assert log.checked, "check_dedup 被调(打桩生效自证)"


def test_notify_prune_alert_send_path(monkeypatch):
    log = _NotifyLog(suppressed=False)
    monkeypatch.setattr(notify, "send", log.send)
    monkeypatch.setattr(notify, "check_dedup", log.check_dedup)
    monkeypatch.setattr(notify, "update_dedup", log.update_dedup)
    ur._notify_prune_alert(TEST_BUCKET, "pre-upload/", "list-failed", "X: y")
    assert len(log.sent) == 1 and log.sent[0][1] is True, "list-failed 也告警(旧 key 堆积无人知晓)"
    assert log.updated == [f"r2_prune_{TEST_BUCKET}_pre-upload/"], "发过即占窗"


# ── ④ 异常量中止(F1 返修按层校准: backup 层缺省 500, pre-upload 层 6000) ────────
def test_prune_layer_over_limit_aborts(monkeypatch, nlog):
    """backup 层 600 个待删 > 缺省上限 500 ⇒ 整轮零删除 + 告警(各层日滑出实测 0-6 个/天)。"""
    keys = []
    for i in range(600):  # 600 个不同 <name>, 每个配「最新留 + 超期删」两份
        nm = f"db{i}"
        keys.append(f"backup/{nm}_{(NOW - timedelta(days=1)).strftime('%Y%m%d')}.db.gz")   # 最新 留
        keys.append(f"backup/{nm}_{(NOW - timedelta(days=9)).strftime('%Y%m%d')}.db.gz")    # 超期 删
    monkeypatch.setattr(ur, "_list_keys", lambda prefix, bucket=None: keys)
    calls = _mk_s3(monkeypatch)
    deleted = ur._prune_layer("backup/", 4, bucket=TEST_BUCKET, now=NOW)
    assert deleted == 0 and not calls, "600 个待删 > 缺省上限 500 ⇒ 整轮零删除"
    assert len(nlog.sent) == 1, "中止必须告警(over-max-per-round)"
    assert "over-max-per-round" in nlog.sent[0][0]


# ── ⑤ 底线对账(F2 返修: 独立构造, 生产可达) ─────────────────────────────────
def test_prune_safety_check_intersection_blocks():
    """单元级: 检查器对相交集的行为(生产路径经独立构造 keep 传入, 见下方两用例)。"""
    stale = ["a", "b"]
    keep = {"b", "c"}
    ok, reason = ur._prune_safety_check(TEST_BUCKET, "backup/", stale, keep)
    assert not ok and "whitelist-intersection" in reason, "待删集与底线集相交必须中止"


def test_prune_safety_check_ok(monkeypatch, nlog):
    ok, reason = ur._prune_safety_check(TEST_BUCKET, "backup/", ["a", "b"], {"c"})
    assert ok and reason == "" and not nlog.sent, "正常量级且无交集应放行零告警"


def test_prune_safety_check_per_layer_limit(monkeypatch, nlog):
    """F1: 同一函数按层取上限——pre-upload/ 用 6000, 未配置层用缺省 500。"""
    ok1, _ = ur._prune_safety_check(TEST_BUCKET, "pre-upload/",
                                    [f"k{i}" for i in range(6000)], set())
    ok2, reason2 = ur._prune_safety_check(TEST_BUCKET, "backup/",
                                          [f"k{i}" for i in range(501)], set())
    assert ok1, "pre-upload 6000 个应放行(=上限, 非 >)"
    assert not ok2 and "500" in reason2, "backup 层 501 个走缺省 500 中止"


def test_prune_pre_upload_negative_window_recent_floor_blocks(monkeypatch, nlog):
    """F2 生产可达构造: pre-upload 窗口配负 ⇒ 当日 key 落进待删集 → 独立前缀底线拦截。

    当日底线(纯前缀匹配)与 stale 判定(日期解析+cutoff)是两条路径, 窗口参数错即触发。
    """
    monkeypatch.setattr(ur, "BACKUP_BUCKET", TEST_BUCKET)
    monkeypatch.setattr(ur, "_PREUPLOAD_RETENTION_DAYS", -1)
    today = NOW.strftime("%Y%m%d")
    keys = [f"pre-upload/{today}/data/f{i}.json" for i in range(3)]
    monkeypatch.setattr(ur, "_list_keys", lambda prefix, bucket=None: keys)
    calls = _mk_s3(monkeypatch)
    ur._prune_pre_upload(today, label="test", now=NOW)
    assert not calls, "当日 key 进待删集必须整轮中止(底线拦截)"
    assert len(nlog.sent) == 1 and "whitelist-intersection" in nlog.sent[0][0]


def test_prune_state_captures_negative_window_recent_floor_blocks(monkeypatch, nlog):
    """F2 生产可达构造: state 层 keep_days 配负 ⇒ 当日 state key 落进待删集 → 拦截。"""
    today = NOW.strftime("%Y%m%d")
    keys = [f"backup/state_{today}.tar.gz"]
    monkeypatch.setattr(ur, "_list_keys", lambda prefix, bucket=None: list(keys))
    calls = _mk_s3(monkeypatch)
    deleted = ur._prune_state_captures(keep_days=-1, bucket=TEST_BUCKET, now=NOW)
    assert deleted == 0 and not calls, "当日 state key 进待删集必须整轮中止"
    assert len(nlog.sent) == 1 and "whitelist-intersection" in nlog.sent[0][0]


# ── ⑥ _prune_pre_upload: 到期删 / 未到期留 / 失败计数 / 异常量中止 ────────────
def test_prune_pre_upload_stale_fresh(monkeypatch, nlog):
    """保留期 1 天(#429 D1): cutoff = 今天−1, 删 < cutoff ⇒ 留今天/昨天, 删前天起。"""
    monkeypatch.setattr(ur, "BACKUP_BUCKET", TEST_BUCKET)
    yday = f"pre-upload/{(NOW - timedelta(days=1)).strftime('%Y%m%d')}/data/z.json"   # =cutoff 留
    minus2 = f"pre-upload/{(NOW - timedelta(days=2)).strftime('%Y%m%d')}/data/w.json"  # <cutoff 删
    old = f"pre-upload/{(NOW - timedelta(days=3)).strftime('%Y%m%d')}/data/x.json"
    fresh = f"pre-upload/{NOW.strftime('%Y%m%d')}/data/x.json"
    older = f"pre-upload/{(NOW - timedelta(days=5)).strftime('%Y%m%d')}/data/y.json"
    monkeypatch.setattr(ur, "_list_keys",
                        lambda prefix, bucket=None: [old, fresh, older, minus2, yday])
    calls = _mk_s3(monkeypatch)
    ur._prune_pre_upload(NOW.strftime("%Y%m%d"), label="test", now=NOW)
    assert sorted(c[1] for c in calls) == sorted([old, older, minus2]), \
        "只删 >1 天(早于昨天)的, 今天/昨天留"


def test_prune_pre_upload_non204_not_counted_and_alerts(monkeypatch, nlog, capsys):
    monkeypatch.setattr(ur, "BACKUP_BUCKET", TEST_BUCKET)
    old = f"pre-upload/{(NOW - timedelta(days=3)).strftime('%Y%m%d')}/data/x.json"
    monkeypatch.setattr(ur, "_list_keys", lambda prefix, bucket=None: [old])
    _mk_s3(monkeypatch, status=500)  # DELETE 失败
    ur._prune_pre_upload(NOW.strftime("%Y%m%d"), label="test", now=NOW)
    out = capsys.readouterr().out
    assert "删除 0/1" in out, "非 204 不计成功(#393 前不查状态码的假计数已根治)"
    assert len(nlog.sent) == 1, "删除失败必须告警不静默"
    assert nlog.checked[0][0] == f"r2_prune_{TEST_BUCKET}_pre-upload/"


def test_prune_pre_upload_peak_4244_deletes(monkeypatch, nlog):
    """F1 锚定: 实测日峰值 4244(2026-12-16)个待删 < 按层上限 6000 ⇒ 正常删除零告警。

    F1 根因: 原 500 上限对 pre-upload 正常量级误判 → 每轮中止 + critical 轰炸 + 只进不出复发。
    """
    monkeypatch.setattr(ur, "BACKUP_BUCKET", TEST_BUCKET)
    d_old = (NOW - timedelta(days=3)).strftime("%Y%m%d")
    keys = [f"pre-upload/{d_old}/data/f{i}.json" for i in range(4244)]
    monkeypatch.setattr(ur, "_list_keys", lambda prefix, bucket=None: keys)
    calls = _mk_s3(monkeypatch)
    ur._prune_pre_upload(NOW.strftime("%Y%m%d"), label="test", now=NOW)
    assert len(calls) == 4244, "实测日峰值量级必须正常放行(按层上限 6000)"
    assert not nlog.sent, "正常量级放行 ⇒ 零告警"


def test_prune_pre_upload_over_limit_aborts(monkeypatch, nlog):
    monkeypatch.setattr(ur, "BACKUP_BUCKET", TEST_BUCKET)
    d_old = (NOW - timedelta(days=3)).strftime("%Y%m%d")
    keys = [f"pre-upload/{d_old}/data/f{i}.json" for i in range(6001)]
    monkeypatch.setattr(ur, "_list_keys", lambda prefix, bucket=None: keys)
    calls = _mk_s3(monkeypatch)
    ur._prune_pre_upload(NOW.strftime("%Y%m%d"), label="test", now=NOW)
    assert not calls, "6001 个待删 > 按层上限 6000 ⇒ 整轮零删除"
    assert len(nlog.sent) == 1, "中止必须告警"
    assert "over-max-per-round" in nlog.sent[0][0] and "6000" in nlog.sent[0][2], \
        "告警详情应含按层上限值 6000"


def test_prune_pre_upload_list_fail_alerts(monkeypatch, nlog):
    monkeypatch.setattr(ur, "BACKUP_BUCKET", TEST_BUCKET)

    def boom(prefix, bucket=None):
        raise RuntimeError("list down")

    monkeypatch.setattr(ur, "_list_keys", boom)
    ur._prune_pre_upload(NOW.strftime("%Y%m%d"), label="test", now=NOW)
    assert len(nlog.sent) == 1, "LIST 失败也告警(否则堆积无人知晓)"


# ── ⑦ _prune_state_captures: 过期删 / 常量 7 天 / 失败告警 ────────────────────
def test_prune_state_captures_stale_fresh(monkeypatch, nlog):
    keys = [
        f"backup/state_{(NOW - timedelta(days=6)).strftime('%Y%m%d')}.tar.gz",   # 7 天窗口内 留
        f"backup/state_{(NOW - timedelta(days=8)).strftime('%Y%m%d')}.tar.gz",   # 超 7 天 删
        "backup/sentiment_20261216.db.gz",                                        # 非本层, 不动
    ]
    monkeypatch.setattr(ur, "_list_keys", lambda prefix, bucket=None: list(keys))
    calls = _mk_s3(monkeypatch)
    deleted = ur._prune_state_captures(bucket=TEST_BUCKET, now=NOW)
    assert deleted == 1 and [c[1] for c in calls] == [keys[1]], "只删超 7 天的 state 集合"
    assert not nlog.sent


def test_prune_state_captures_default_uses_param_zone(monkeypatch, nlog):
    """keep_days 缺省取参数区 R2_STATE_CAPTURE_KEEP_DAYS(7), 不再散写默认。"""
    keys = [f"backup/state_{(NOW - timedelta(days=8)).strftime('%Y%m%d')}.tar.gz"]
    monkeypatch.setattr(ur, "_list_keys", lambda prefix, bucket=None: list(keys))
    calls = _mk_s3(monkeypatch)
    deleted = ur._prune_state_captures(bucket=TEST_BUCKET, now=NOW)  # 不传 keep_days
    assert deleted == 1 and calls, "缺省走参数区常量 7 天(8 天前 ⇒ 删)"


def test_prune_state_captures_fail_alerts(monkeypatch, nlog):
    keys = [f"backup/state_{(NOW - timedelta(days=15)).strftime('%Y%m%d')}.tar.gz"]
    monkeypatch.setattr(ur, "_list_keys", lambda prefix, bucket=None: list(keys))
    _mk_s3(monkeypatch, status=403)
    deleted = ur._prune_state_captures(bucket=TEST_BUCKET, now=NOW)
    assert deleted == 0
    assert len(nlog.sent) == 1 and nlog.checked[0][0] == f"r2_prune_{TEST_BUCKET}_backup/state_*"


# ── ⑧ 隔天仍绿自证: now 平移一天结果不变(判据只依赖注入 now, 不取真实今天) ──
def test_prune_layer_day_shift_stable(monkeypatch, nlog):
    keys = [f"backup/sentiment_{(NOW - timedelta(days=5)).strftime('%Y%m%d')}.db.gz",
            f"backup/sentiment_{(NOW - timedelta(days=1)).strftime('%Y%m%d')}.db.gz"]
    monkeypatch.setattr(ur, "_list_keys", lambda prefix, bucket=None: list(keys))
    for shifted in (NOW, NOW + timedelta(days=1), NOW - timedelta(days=1)):
        calls = _mk_s3(monkeypatch)
        ur._prune_layer("backup/", 4, bucket=TEST_BUCKET, now=shifted)
        # 相对判定(与注入 now 的日期差)不随真实运行日漂移
        assert len(calls) == 1 and calls[0][1] == keys[0]
