"""业务数据巡逻 P1 证据用例(2026-12-25 #434; inventory §4.2)。

覆盖:
  · P1-1 checker 23 行业/概念数量(正常 31/91 / 塌陷 30/90 / 文件缺失)+ 与 checker 22 分工
    (last_date 旧由 cross_date:industry_meta 报, 不双报同一轴)。
  · P1-4 checker 17 内容下限: news_digest 空数组/旧 date(即使 mtime 新)/正常; daily_brief
    正文空 vs 正常 —— 证明「只看 mtime/meta.date」的零值盲区已闭合。
  · P1-5 check_preupload_backup: 21:30 后有上传活动但 runs=0 → NO_RUN_UPLOADED;
    无活动 → NO_RUN 合法; 有完成记录 → 原 OK 语义不变; 21:30 前不升级。
  · P1-7 D1 读回判定(纯函数注入, 不联网): T-1 通过 / 落后 warn / 读不到 unobservable warn。

时间纪律(L51): 全部用固定 datetime + 相对 now 回拨 mtime, 不取真实今天/现在。
通知纪律: 只调返回 Finding 的检查函数, 不跑 run()/notify。
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path

import check_data_gap_alerts as cg
import check_preupload_backup as pu

TD = ["20261221", "20261222", "20261223", "20261224"]
NOW = datetime(2026, 12, 24, 22, 35)


def _cal(root: Path) -> None:
    (root / "data").mkdir(parents=True, exist_ok=True)
    (root / "data" / "trade_dates.txt").write_text("\n".join(TD) + "\n", encoding="utf-8")


def _json(root: Path, name: str, obj) -> Path:
    d = root / "static-site" / "data"
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    return p


def _industry(idx: int = 31, con: int = 91, last: str = "20261224") -> dict:
    return {"heatmap": [{"id": "sw_801010", "last_date": last}],
            "index_ids": [f"sw_{i:06d}" for i in range(idx)],
            "concept_ids": [f"thsc_{i:06d}" for i in range(con)]}


# ── P1-1 行业/概念数量 ──────────────────────────────────────────────
def test_industry_counts_ok(tmp_path):
    _cal(tmp_path)
    _json(tmp_path, "industry-all-meta.json", _industry())
    assert cg.check_industry_meta_volume(tmp_path, NOW) == []


def test_industry_counts_collapse_severe(tmp_path):
    _cal(tmp_path)
    _json(tmp_path, "industry-all-meta.json", _industry(idx=30, con=90))
    fs = cg.check_industry_meta_volume(tmp_path, NOW)
    assert [f.key for f in fs] == ["data_gap:industry_meta_counts"]
    assert fs[0].level == "severe"
    assert "30" in fs[0].title and "90" in fs[0].title


def test_industry_file_missing_severe(tmp_path):
    _cal(tmp_path)
    fs = cg.check_industry_meta_volume(tmp_path, NOW)
    assert fs and fs[0].level == "severe" and fs[0].key == "data_gap:industry_meta_counts"


def test_industry_non_trading_day_skipped(tmp_path):
    _cal(tmp_path)
    _json(tmp_path, "industry-all-meta.json", _industry(idx=1, con=1))
    # 2026-12-25 是交易日, 但日历只到 12-24 → 不在日历 ⇒ 不判(采集闸门负责)
    assert cg.check_industry_meta_volume(tmp_path, datetime(2026, 12, 25, 22, 35)) == []


def test_industry_date_owned_by_cross_checker_not_duplicated(tmp_path):
    """last_date 旧: checker 23 不报日期轴; checker 22 报 cross_date:industry_meta。"""
    _cal(tmp_path)
    _json(tmp_path, "industry-all-meta.json", _industry(last="20261223"))
    assert cg.check_industry_meta_volume(tmp_path, NOW) == []
    keys = {f.key for f in cg.check_cross_product_dates(tmp_path, NOW)}
    assert "data_gap:cross_date:industry_meta" in keys


# ── P1-4 news / brief 内容下限 ─────────────────────────────────────
def _mustreach(tmp_path: Path):
    return cg.check_mustreach_files(tmp_path, NOW)


def test_news_empty_array_warns_even_if_mtime_fresh(tmp_path):
    _cal(tmp_path)
    p = _json(tmp_path, "news_digest.json", {"date": "2026-12-24", "news": []})
    os.utime(p, (NOW.timestamp() - 3600, NOW.timestamp() - 3600))  # mtime 新, 旧判据会放过
    fs = [f for f in _mustreach(tmp_path) if f.key == "mustreach:news_digest"]
    assert fs and fs[0].level == "warn" and "news" in fs[0].detail


def test_news_stale_date_warns_even_if_mtime_fresh(tmp_path):
    _cal(tmp_path)
    p = _json(tmp_path, "news_digest.json",
              {"date": "2026-12-18", "news": [{"title": f"n{i}"} for i in range(40)]})
    os.utime(p, (NOW.timestamp() - 3600, NOW.timestamp() - 3600))
    fs = [f for f in _mustreach(tmp_path) if f.key == "mustreach:news_digest"]
    assert fs and "date=" in fs[0].detail


def test_news_normal_no_finding(tmp_path):
    _cal(tmp_path)
    p = _json(tmp_path, "news_digest.json",
              {"date": "2026-12-24", "news": [{"title": f"n{i}"} for i in range(40)]})
    os.utime(p, (NOW.timestamp() - 3600, NOW.timestamp() - 3600))
    assert not [f for f in _mustreach(tmp_path) if f.key == "mustreach:news_digest"]


def test_daily_brief_empty_text_warns(tmp_path):
    _cal(tmp_path)
    _json(tmp_path, "daily_brief.json", {"meta": {"date": "20261224"}, "text": {}})
    fs = [f for f in _mustreach(tmp_path) if f.key == "mustreach:daily_brief_content"]
    assert fs and fs[0].level == "warn"


def test_daily_brief_t_minus_1_date_warns_content(tmp_path):
    """P1-4: 正文在但 date 停在 T-1 → 内容 warn(B2 缺报 severe 仍在 ≥2 交易日)。"""
    _cal(tmp_path)
    _json(tmp_path, "daily_brief.json",
          {"meta": {"date": "20261223"},
           "text": {"review": "x" * 100, "trend": "y" * 100,
                    "watch": "z" * 100, "risk": "w" * 100}})
    fs = [f for f in _mustreach(tmp_path) if f.key.startswith("mustreach:daily_brief")]
    assert len(fs) == 1 and fs[0].key == "mustreach:daily_brief_content"
    assert fs[0].level == "warn" and "20261223" in fs[0].title


def test_daily_brief_stale_date_still_severe(tmp_path):
    """内容下限不能把原有「缺报 severe」降级: 日期旧仍是 severe。"""
    _cal(tmp_path)
    _json(tmp_path, "daily_brief.json",
          {"meta": {"date": "20261218"},
           "text": {"review": "x" * 100, "trend": "y" * 100,
                    "watch": "z" * 100, "risk": "w" * 100}})
    fs = [f for f in _mustreach(tmp_path) if f.key == "mustreach:daily_brief_json"]
    assert fs and fs[0].level == "severe"


def test_daily_brief_normal_text_no_finding(tmp_path):
    _cal(tmp_path)
    _json(tmp_path, "daily_brief.json",
          {"meta": {"date": "20261224"},
           "text": {"review": "x" * 100, "trend": "y" * 100,
                    "watch": "z" * 100, "risk": "w" * 100}})
    assert not [f for f in _mustreach(tmp_path) if f.key.startswith("mustreach:daily_brief")]


# ── P1-5 pre-upload NO_RUN 可见化 ──────────────────────────────────
def _preupload_stat(tmp_path: Path, lines, day="20261224") -> dict:
    logs = tmp_path / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "upload_r2.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return pu.scan_today_logs(logs, day)


def test_preupload_no_run_with_activity_warns_after_2130(tmp_path):
    stat = _preupload_stat(tmp_path, ["[upload_r2] 备份开始 day=20261224 run_id=r1"])
    rc, verdict, msg, _, _ = pu.evaluate(0, stat, day="20261224", now_hhmm=22 * 60 + 35)
    assert (rc, verdict) == (0, "NO_RUN_UPLOADED")
    assert "runs=0" in msg


def test_preupload_no_run_without_activity_is_legal(tmp_path):
    stat = _preupload_stat(tmp_path, ["[intraday] 上传完成"])
    rc, verdict, _, _, _ = pu.evaluate(0, stat, day="20261224", now_hhmm=22 * 60 + 35)
    assert (rc, verdict) == (0, "NO_RUN")


def test_preupload_no_run_before_2130_not_upgraded(tmp_path):
    stat = _preupload_stat(tmp_path, ["[upload_r2] 备份开始 day=20261224 run_id=r1"])
    rc, verdict, _, _, _ = pu.evaluate(0, stat, day="20261224", now_hhmm=20 * 60)
    assert (rc, verdict) == (0, "NO_RUN")


def test_preupload_with_done_record_keeps_ok(tmp_path):
    stat = _preupload_stat(tmp_path, [
        "[upload_r2] 备份开始 day=20261224 run_id=r1",
        "[upload_r2] 备份完成 copied=2 skipped=1 failed=0",
    ])
    rc, verdict, _, _, _ = pu.evaluate(2, stat, day="20261224", now_hhmm=22 * 60 + 35)
    assert (rc, verdict) == (0, "OK")


# ── 注册形状守卫(P1 两 checker 必须真挂进 run(); L52「实现了没接线」) ──
def test_p1_checkers_registered_in_run():
    root = Path(__file__).absolute().parent.parent.parent
    src = (root / "scripts" / "check_data_gap_alerts.py").read_text(encoding="utf-8")
    run_block = src[src.index("def run(repo: Path"):src.index("def run_deploy_gate")]
    for name in ("check_industry_meta_volume", "check_d1_sync_freshness"):
        assert f"def {name}(repo: Path, today: datetime" in src, f"缺函数定义: {name}"
        assert f"findings += {name}(repo, today)" in run_block, \
            f"run() 未注册 {name}(删注册 = self-test 绿但生产静默不跑)"


# ── P1-7 D1 读回(纯函数, 零网络) ────────────────────────────────
def test_d1_score_date_t_minus_1_pass(tmp_path):
    _cal(tmp_path)
    fs = cg.check_d1_sync_freshness(
        tmp_path, NOW, fetch_meta=lambda _r: ({"score_date": "20261223"}, ""))
    assert fs == []


def test_d1_stale_warns(tmp_path):
    _cal(tmp_path)
    fs = cg.check_d1_sync_freshness(
        tmp_path, NOW, fetch_meta=lambda _r: ({"score_date": "20261221"}, ""))
    assert [f.key for f in fs] == ["data_gap:d1_sync:stale"]
    assert fs[0].level == "warn"


def test_d1_missing_score_date_warns(tmp_path):
    _cal(tmp_path)
    fs = cg.check_d1_sync_freshness(
        tmp_path, NOW, fetch_meta=lambda _r: ({"rows": "1"}, ""))
    assert [f.key for f in fs] == ["data_gap:d1_sync:stale"]
    assert "score_date" in fs[0].title


def test_d1_unobservable_warns_stable_key(tmp_path):
    _cal(tmp_path)
    fs = cg.check_d1_sync_freshness(
        tmp_path, NOW, fetch_meta=lambda _r: (None, "凭据缺失"))
    assert [f.key for f in fs] == ["data_gap:d1_sync:unobservable"]
    assert fs[0].level == "warn"


def test_date_normalizer_handles_dash_format():
    assert cg._d8("2026-12-25") == "20261225"
    assert cg._d8("20261225") == "20261225"
    assert cg._d8(None) == ""
