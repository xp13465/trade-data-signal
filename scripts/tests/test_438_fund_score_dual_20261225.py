# -*- coding: utf-8 -*-
"""#438(2026-12-25) CF 兜底陈旧根治·方案 A 证据用例(写侧双写 + 读侧对账 + 冒烟断言)。

依据: docs/ops/cf-fallback-staleness-20261225.md
  · 病灶: /data/fund_score*.json 是 2026-08-29 一次性上传的旧副本(date=20260828), 零写入通道;
    worker 给它 600s 日更 TTL、前端 fetchJSON 第三级兜底指向它 ⇒ 兜底触发时返回旧 Top100 假成功。
  · 修法: cmd_upload_fund_score 双写 fund_score/ + data/(唯一写者), 两前缀各自 purge;
    冒烟 P0-18 改 date 相等断言; 22:35 巡逻新增两前缀 date 对账(checker 25)。

本文件断言分组:
  [W] 写侧双写: 规范前缀成功后 → data/ 前缀同批文件再写 + purge "/r2/" 与 "/";
      规范前缀失败 → 不写 data/(先规范后兜底) + loud; data/ 失败 → 同通道 loud + exit 1。
  [X] 单写者契约: _DATA_EXCLUDE_PREFIXES 仍含 fund_score(防 data-large/all-data 抢写)。
  [R] 读侧对账(checker 25): 同日零命中 / 0828≠1224 severe(键稳定) / 读不到+缺 date unobservable warn。
  [S] 冒烟 P0-18: 文档 curl 同时打两前缀并断言 date 相等(判别力: 修复前 FAIL)。

⚠️ §18 L48 / memory notify-script-selftest-must-stub: notify 先装桩 + 真实 send 挂陷阱;
   _upload_glob / purge_cache 全打桩, 零真实 PUT / 零外发。
⚠️ L51: 全部固定日期(20260828/20261224), 不取真实今天。
"""
import sys
import types
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).absolute().parent.parent  # scripts/tests -> scripts
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import upload_r2 as ur  # noqa: E402  (conftest §④ 已铺 .env 垫片, CI 可 import)
import check_data_gap_alerts as cg  # noqa: E402


# ─────────────────────────── 打桩 ───────────────────────────

def _install_notify_stub(monkeypatch):
    """sys.modules['notify'] -> Fake; 真实 send 挂陷阱(触达即炸, 证打桩生效)。"""
    # 防外部环境把通道告警切成「延后模式」致 send 不触发(测试应逐字走即时告警)
    monkeypatch.delenv("R2_DEFER_CHANNEL_ALERT", raising=False)
    monkeypatch.delenv("R2_CHANNEL_FAIL_RECORD", raising=False)
    import notify as real_notify
    trap = []

    def _trap(*a, **k):
        trap.append((a, k))
        raise AssertionError("真实 notify.send 被触达 = 打桩失效(§18 L48)!")

    monkeypatch.setattr(real_notify, "send", _trap)
    calls = []
    fake = types.ModuleType("notify")

    def _send(subject, body, **kw):
        calls.append(("send", subject, body, dict(kw)))

    def _check_dedup(key, window):
        calls.append(("check_dedup", key, window))
        return False  # 未发过 -> 允许发

    def _update_dedup(key):
        calls.append(("update_dedup", key))

    fake.send = _send
    fake.check_dedup = _check_dedup
    fake.update_dedup = _update_dedup
    monkeypatch.setitem(sys.modules, "notify", fake)
    return calls, trap


def _stub_upload(monkeypatch, results):
    """_upload_glob 打桩: results = {prefix: (ok,total,failed,keys)} 或 callable。"""
    seen = []

    def _fake(local_dir, patterns, r2_prefix, **kw):
        seen.append({"local_dir": str(local_dir), "patterns": list(patterns),
                     "prefix": r2_prefix, "kw": kw})
        r = results[r2_prefix]
        if callable(r):
            r = r()
        return r

    monkeypatch.setattr(ur, "_upload_glob", _fake)
    purge = []
    monkeypatch.setattr(ur, "purge_cache",
                        lambda keys, cache_prefix="/", **kw: purge.append((list(keys), cache_prefix)))
    return seen, purge


_OK_CANON = (2, 2, [], ["fund_score/fund_score.json", "fund_score/fund_score_top.json"])
_OK_DATA = (2, 2, [], ["data/fund_score.json", "data/fund_score_top.json"])


# ─────────────────────────── [W] 双写 ───────────────────────────

def test_w1_success_double_write_and_two_purges(monkeypatch):
    calls, trap = _install_notify_stub(monkeypatch)
    seen, purge = _stub_upload(monkeypatch, {"fund_score": _OK_CANON, "data": _OK_DATA})
    ur.cmd_upload_fund_score()
    assert [c["prefix"] for c in seen] == ["fund_score", "data"], "应先规范前缀后兜底前缀"
    assert seen[1]["patterns"] == ["fund_score*.json"]
    assert purge == [(_OK_CANON[3], "/r2/"), (_OK_DATA[3], "/")], "两前缀各自 purge"
    assert calls == [] and trap == [], "成功路径零告警"


def test_w2_canonical_fail_no_data_write(monkeypatch):
    calls, trap = _install_notify_stub(monkeypatch)
    seen, purge = _stub_upload(monkeypatch, {"fund_score": (1, 2, ["fund_score_top.json"], []),
                                             "data": _OK_DATA})
    with pytest.raises(SystemExit):
        ur.cmd_upload_fund_score()
    assert [c["prefix"] for c in seen] == ["fund_score"], "规范前缀失败不得写兜底前缀"
    assert purge == [], "失败不 purge"
    sends = [c for c in calls if c[0] == "send"]
    assert len(sends) == 1 and "fund-score" in sends[0][1] and trap == []
    assert "1/2" in sends[0][1]


def test_w3_data_fail_loud_same_channel(monkeypatch):
    calls, trap = _install_notify_stub(monkeypatch)
    seen, purge = _stub_upload(monkeypatch, {"fund_score": _OK_CANON,
                                             "data": (1, 2, ["fund_score_top.json"], [])})
    with pytest.raises(SystemExit):
        ur.cmd_upload_fund_score()
    assert [c["prefix"] for c in seen] == ["fund_score", "data"]
    assert purge == [(_OK_CANON[3], "/r2/")], "data/ 失败不 purge /data/"
    sends = [c for c in calls if c[0] == "send"]
    assert len(sends) == 1
    subj, body = sends[0][1], sends[0][2]
    assert "fund-score-data" in subj and "1/2" in subj, "兜底前缀失败必须 loud(同通道文案)"
    assert "/data/" in body or "data/" in body
    dedup = [c for c in calls if c[0] == "check_dedup"]
    assert dedup and dedup[0][1] == "r2_channel_upload_fail_fund-score-data"
    assert trap == []


def test_w4_source_shape_guard():
    src = (SCRIPTS / "upload_r2.py").read_text(encoding="utf-8")
    fn = src[src.index("def cmd_upload_fund_score"):
             src.index("def _etf_score_on_fail")]
    assert '_upload_glob(data_dir, ["fund_score*.json"], "fund_score")' in fn
    assert '_upload_glob(data_dir, ["fund_score*.json"], "data")' in fn, "必须双写 data/ 前缀"
    assert 'purge_cache(uploaded_keys, cache_prefix="/r2/")' in fn
    assert 'purge_cache(uploaded_keys_d, cache_prefix="/")' in fn, "data/ 前缀须 purge / 路由"
    assert "#438" in fn


# ─────────────────────────── [X] 单写者契约 ───────────────────────────

def test_x1_data_uploaders_still_exclude_fund_score():
    assert "fund_score" in ur._DATA_EXCLUDE_PREFIXES, \
        "data-large/all-data 必须继续排除 fund_score, 否则同 key 双写者抢写"


# ─────────────────────────── [R] 读侧对账 ───────────────────────────

def test_r1_same_date_zero_finding():
    fs = cg.check_fund_score_dual(
        Path("."), cg.datetime(2026, 12, 25),
        fetch=lambda: ({"data": {"date": "20261224", "count": 100},
                        "canonical": {"date": "20261224", "count": 100}}, ""))
    assert fs == []


def test_r2_stale_fallback_severe():
    fs = cg.check_fund_score_dual(
        Path("."), cg.datetime(2026, 12, 25),
        fetch=lambda: ({"data": {"date": "20260828", "count": 100},
                        "canonical": {"date": "20261224", "count": 100}}, ""))
    assert [(f.key, f.level) for f in fs] == [("data_gap:fund_score_dual", "severe")]
    assert "20260828" in fs[0].title and "20261224" in fs[0].title
    assert "落后" in fs[0].detail and "upload-fund-score" in fs[0].detail, "处置须指明补双写命令"


def test_r3_unobservable_and_no_date_warn():
    un = cg.check_fund_score_dual(Path("."), cg.datetime(2026, 12, 25),
                                  fetch=lambda: (None, "data 拉取失败(超时)"))
    assert [(f.key, f.level) for f in un] == [("data_gap:fund_score_dual:unobservable", "warn")]
    nod = cg.check_fund_score_dual(
        Path("."), cg.datetime(2026, 12, 25),
        fetch=lambda: ({"data": {}, "canonical": {"date": "20261224"}}, ""))
    assert [f.key for f in nod] == ["data_gap:fund_score_dual:unobservable"]


def test_r4_wired_into_run_too():
    src = (SCRIPTS / "check_data_gap_alerts.py").read_text(encoding="utf-8")
    assert "findings += check_fund_score_dual(repo, today)" in src, "checker 25 必须挂进 run()"


def test_r5_same_date_content_mismatch_severe():
    """同日但 count/条数不同 = 只写了一侧/写一半, 应 severe(内容级二次对账, 不靠 ETag)。"""
    fs = cg.check_fund_score_dual(
        Path("."), cg.datetime(2026, 12, 25),
        fetch=lambda: ({"data": {"date": "20261224", "count": 100, "data": [{}] * 100},
                        "canonical": {"date": "20261224", "count": 100, "data": [{}] * 99}}, ""))
    assert [(f.key, f.level) for f in fs] == [("data_gap:fund_score_dual", "severe")]
    assert "内容规模不同" in fs[0].title


# ─────────────────────────── [S] 冒烟 P0-18 ───────────────────────────

def test_s1_smoke_p0_18_asserts_date_equal():
    doc = (SCRIPTS.parent / "docs" / "smoke-checklist.md").read_text(encoding="utf-8")
    sec = doc[doc.index("### P0-18"):doc.index("### P0-19")]
    assert "https://ss.fx8.store/data/fund_score_top.json" in sec
    assert "https://ss.fx8.store/r2/fund_score/fund_score_top.json" in sec
    assert "date_equal" in sec and "FAIL" in sec, "须断言两前缀 date 相等并有 FAIL 分支"
