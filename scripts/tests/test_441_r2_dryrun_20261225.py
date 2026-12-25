# -*- coding: utf-8 -*-
"""#441(2026-12-25)`upload_r2.py --dry-run` 假演练修复·证据用例(§5.7 事先写定)。

依据(#438 审查实锤的 pre-existing 缺陷):
  · `upload_r2.py` 把 upload-offshore-fund / upload-fund-score 等列进 `_DRY_RUN_CONSUMERS` 白名单,
    但 `_upload_glob` / `s3_request` / `purge_cache` 均无 `_DRY_RUN` 分支 ⇒ `--dry-run` 仍真写生产桶;
    #438 又把 fund_score 真实写面从 1 前缀扩到 2(fund_score/ + data/)。
  · 修法: 在**统一写出口**三重短路——s3_request 写方法(PUT/DELETE/POST)、_upload_glob 全通道、
    purge_cache 的 POST /api/purge-cache。读(GET/HEAD)不短路。白名单外命令行为不变。

证据用例(§5.7 三条 + purge/回退):
  [①] --dry-run 下全通道零 PUT: 命令级(cmd_upload_fund_score / cmd_upload_offshore_fund)真跑,
      把 http.client.HTTPSConnection 换陷阱(任何真实建连即炸)⇒ 全程零外发, 证明零 PUT/零 HEAD/零 POST。
  [①'] 底层单点: s3_request(PUT/DELETE/POST)+ _DRY_RUN ⇒ 返回 200、零建连; GET 不短路(证明读不受影响)。
  [③] purge 也不发: purge_cache 非空 keys + _DRY_RUN ⇒ 不发 POST、返回 True、打印将 purge 的 key。
  [④] 回退(不传 --dry-run)正常: _DRY_RUN=False 时 cmd_upload_fund_score 真走两条 PUT 路径
      (fund_score/ + data/)且两前缀各自 purge ⇒ 非 dry-run 行为不变。

⚠️ L48 / memory notify-script-selftest-must-stub: notify 先装桩; 真实 send 挂陷阱。
⚠️ L51: 全程固定文件名, 不取真实今天。
"""
import sys
import types
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).absolute().parent.parent  # scripts/tests -> scripts
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import upload_r2 as ur  # noqa: E402  (conftest 已铺 .env 垫片, CI 可 import)


# ─────────────────────────── 公用打桩 ───────────────────────────

class _NetTrap(Exception):
    """既非 OSError 子类(避免 s3_request 内层重复重试), 触达即证明发生了真实外发。"""


def _install_conn_trap(monkeypatch):
    """把 http.client.HTTPSConnection 换成陷阱: 任何真实建连 = 外发 = 失败。"""
    def _boom(*a, **k):
        raise _NetTrap("真实网络建连被触发 = --dry-run 零写失效!")
    monkeypatch.setattr(ur.http.client, "HTTPSConnection", _boom)


def _install_notify_stub(monkeypatch):
    """notify 装桩 + 真实 send 挂陷阱(#441 成功路径不该发任何告警, 触达即异常)。"""
    import notify as real_notify

    def _trap(*a, **k):
        raise AssertionError("真实 notify.send 被触达 = 打桩失效(§18 L48)!")
    monkeypatch.setattr(real_notify, "send", _trap)
    fake = types.ModuleType("notify")
    fake.send = lambda *a, **k: None
    fake.check_dedup = lambda key, window: True   # 已发过 -> 不触发
    fake.update_dedup = lambda key: None
    monkeypatch.setitem(sys.modules, "notify", fake)


def _make_data_dir(tmp_path, names):
    d = tmp_path / "data"
    d.mkdir(parents=True, exist_ok=True)
    for n in names:
        (d / n).write_text('{"k": "%s"}' % n, encoding="utf-8")
    return tmp_path  # STATIC_DIR 根


def _set_dry_run(monkeypatch, value):
    monkeypatch.setattr(ur, "_DRY_RUN", value, raising=False)


# ─────────────────────────── [①] 命令级零外发 ───────────────────────────

def test_d1_fund_score_dry_run_zero_network(tmp_path, monkeypatch, capsys):
    """cmd_upload_fund_score --dry-run: 两前缀均只打印将 PUT, 全程零真实建连。"""
    _install_notify_stub(monkeypatch)
    _install_conn_trap(monkeypatch)
    _set_dry_run(monkeypatch, True)
    monkeypatch.setattr(ur, "STATIC_DIR", _make_data_dir(tmp_path, ["fund_score.json", "fund_score_top.json"]))

    ur.cmd_upload_fund_score()   # 不抛 = 零外发(陷阱未被触达)

    out = capsys.readouterr()
    combined = out.out + out.err
    assert "将 PUT" in combined, combined
    assert "fund_score/fund_score.json" in combined
    assert "data/fund_score.json" in combined, "data/ 前缀(#438 双写)也必须被 dry-run 覆盖"


def test_d2_offshore_fund_dry_run_zero_network(tmp_path, monkeypatch, capsys):
    """cmd_upload_offshore_fund --dry-run: 只打印将 PUT, 全程零真实建连。"""
    _install_notify_stub(monkeypatch)
    _install_conn_trap(monkeypatch)
    _set_dry_run(monkeypatch, True)
    monkeypatch.setattr(ur, "STATIC_DIR",
                        _make_data_dir(tmp_path, ["offshore_fund_basic.json"]))

    ur.cmd_upload_offshore_fund()

    out = capsys.readouterr()
    combined = out.out + out.err
    assert "将 PUT" in combined, combined
    assert "offshore_fund/offshore_fund_basic.json" in combined


# ─────────────────────────── [①'] 底层单点短路 ───────────────────────────

def test_d3_s3_request_write_methods_short_circuited(monkeypatch):
    """s3_request 写方法(PUT/DELETE/POST)在 _DRY_RUN 下返回 200 且零建连。"""
    _install_conn_trap(monkeypatch)
    _set_dry_run(monkeypatch, True)
    for method in ("PUT", "DELETE", "POST"):
        st, data = ur.s3_request(method, "some/key.json", payload=b"x")
        assert (st, data) == (200, b""), (method, st, data)
    # with_headers 变体同样返回成功三元组
    st, data, hdrs = ur.s3_request("PUT", "some/key.json", payload=b"x", with_headers=True)
    assert (st, data, hdrs) == (200, b"", {})


def test_d4_s3_request_read_not_short_circuited(monkeypatch):
    """GET/HEAD 不受 dry-run 短路(读允许) —— 会尝试建连, 陷阱被触达即证明未短路。"""
    _install_conn_trap(monkeypatch)
    _set_dry_run(monkeypatch, True)
    with pytest.raises(_NetTrap):
        ur.s3_request("GET", "some/key.json")


# ─────────────────────────── [③] purge 零外发 ───────────────────────────

def test_d5_purge_cache_dry_run_no_post(monkeypatch, capsys):
    """purge_cache 非空 keys + _DRY_RUN: 返回 True, 不发 POST, 打印将 purge 的 key。"""
    _install_conn_trap(monkeypatch)
    _set_dry_run(monkeypatch, True)
    keys = ["fund_score/fund_score.json", "fund_score/fund_score_top.json"]
    ret = ur.purge_cache(keys, cache_prefix="/r2/")
    assert ret is True
    out = capsys.readouterr()
    combined = out.out + out.err
    assert "[dry-run] 将 purge 2 个 cache key" in combined, combined
    assert "/r2/fund_score/fund_score.json" in combined


# ─────────────────────────── [④] 非 dry-run 行为不变 ───────────────────────────

def test_d6_non_dry_run_still_writes_both_prefixes(tmp_path, monkeypatch):
    """_DRY_RUN=False: cmd_upload_fund_score 真走两条 PUT 路径(fund_score/ + data/)且两前缀各自 purge。"""
    _install_notify_stub(monkeypatch)
    _set_dry_run(monkeypatch, False)
    monkeypatch.setattr(ur, "STATIC_DIR", _make_data_dir(tmp_path, ["fund_score.json", "fund_score_top.json"]))

    puts = []

    def _fake_s3(method, key, payload=b"", query="", bucket=None, **kw):
        if method == "PUT":
            puts.append((bucket or ur.BUCKET, key))
        return (200, b"")

    monkeypatch.setattr(ur, "s3_request", _fake_s3)
    monkeypatch.setattr(ur, "s3_head", lambda *a, **k: (200, None))
    purges = []
    monkeypatch.setattr(ur, "purge_cache",
                        lambda keys, cache_prefix="/", **kw: purges.append((list(keys), cache_prefix)) or True)

    ur.cmd_upload_fund_score()

    prefixes = sorted({k for _, k in puts})
    assert any(k.startswith("fund_score/") for k in prefixes), prefixes
    assert any(k.startswith("data/") for k in prefixes), prefixes
    assert len(puts) == 4, puts  # 2 文件 × 2 前缀
    assert [p[1] for p in purges] == ["/r2/", "/"], "两前缀各自 purge 语义不变"


def test_d7_consumer_whitelist_shape():
    """用例守卫: 两个真实写缺口命令仍在 dry-run 白名单内(修的就是真消费者)。"""
    assert "upload-fund-score" in ur._DRY_RUN_CONSUMERS
    assert "upload-offshore-fund" in ur._DRY_RUN_CONSUMERS
