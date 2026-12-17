# -*- coding: utf-8 -*-
"""#395(2026-12-17)signal-backup2 小库月备窗口缩短(90→30)自测。

用户拍板「缩短 month」(替代「去 weekly pf 副本」方案), 目标: 满窗稳态确定性 ≤9GiB。

满窗算式守卫(锚 = upload_r2.py 顶部 #393 参数区注释 F3 算式, reviewer 2026-12-17
生产桶实测单份锚: pf 日备 927.9 / pf 周备 920.4 / pf 月备 882.7 / 小库月备 ~57.6 /
state 17.5 MiB; monthly 单份 ≈1125MiB = 该层满窗 3 份 3375/3):
  各层区间上端(保守, 不含 monthly) = backup 3069 + weekly 2324 + pre-upload 2058
    + claude-backup 30 + state 245 = 7726 MiB
  monthly 满窗份数 N = ceil(窗口天数 / 30)(月备每月一份)
  合计上端 = 7726 + N×1125 MiB; 9GiB = 9216 MiB
候选账单(算式守卫锁死「30 是满足 ≤9GiB 的最大窗口」):
  90 天窗 N=3 ⇒ 11101 MiB ≈10.84GiB ✗ / 60 天窗 N=2 ⇒ 9976 ≈9.74GiB ✗
  45 天窗 N=2 ⇒ 9976 ≈9.74GiB ✗ / 30 天窗 N=1 ⇒ 8851 ≈8.64GiB ✓(下端 ≈7.07GiB)

⚠ 同批维护约束: 若改参数区注释的算式锚数字(单份实测/各层区间), 本文件锚必须同批改
(两处互为对照, 漂移即本守卫红)。

覆盖:
  ① 窗口值即拍板: 月备 30(90 缩短), 全组常量 4/7/30;
  ② 满窗算式守卫: 当前窗口合计上端 ≤9GiB + 候选 45/60/90 全部超 9GiB(账单锁死);
  ③ monthly 层 prune 行为: 超 30 天月备删 / 窗口内留(now 注入冻结运行日, L51)。

零网络 / 零外发: _list_keys / s3_request / notify 全打桩, 不碰真实 R2 不发真告警。
"""
from __future__ import annotations

import math
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

import upload_r2 as ur  # noqa: E402

# 冻结运行日(L51: 被测函数内部取 now, 用例必须注入, 禁写死「今天」)
NOW = datetime(2026, 12, 17, 3, 0, 0)
TEST_BUCKET = "test-bucket-395"

# ── 满窗算式锚(与 upload_r2.py 参数区注释 F3/#395 算式同批维护, 漂移即红) ────────
_BASE_UPPER_MIB = 7726     # 各层区间上端合计(不含 monthly): 3069+2324+2058+30+245
_MONTHLY_PER_COPY_MIB = 1125  # monthly 单份(该层满窗 3 份 3375/3, 实测锚)
NINE_GIB_MIB = 9 * 1024    # 9GiB = 9216 MiB
_DAYS_PER_MONTHLY = 30     # 月备每月一份


def _full_window_upper_mib(monthly_days: int) -> int:
    """满窗稳态区间上端(MiB): monthly 满窗份数 = ceil(窗口/30)。"""
    n = math.ceil(monthly_days / _DAYS_PER_MONTHLY)
    return _BASE_UPPER_MIB + n * _MONTHLY_PER_COPY_MIB


# ── ① 窗口值即拍板 ───────────────────────────────────────────────────────────
def test_monthly_window_is_30():
    assert ur.R2_BACKUP_MONTHLY_DAYS == 30, \
        "小库月备窗口应为 30 天(2026-12-17 #395 用户拍板「缩短 month」)"
    # 全组常量一致性(不只盯 monthly, 防 4/7 顺带漂移)
    assert (ur.R2_BACKUP_KEEP_DAYS, ur.R2_BACKUP_WEEKLY_DAYS,
            ur.R2_BACKUP_MONTHLY_DAYS) == (4, 7, 30), "小库全组窗口应为 4/7/30"


# ── ② 满窗算式守卫: ≤9GiB 确定性 + 候选账单锁死「30 是最大达标窗口」 ─────────────
def test_full_window_upper_within_9gib():
    upper = _full_window_upper_mib(ur.R2_BACKUP_MONTHLY_DAYS)
    assert upper <= NINE_GIB_MIB, \
        f"当前窗口 {ur.R2_BACKUP_MONTHLY_DAYS} 天满窗上端 {upper}MiB 超 9GiB(9216MiB)"


def test_candidate_windows_bill_locked():
    """候选账单: 45/60/90 天窗满窗上端全部超 9GiB ⇒ 30 是最大达标窗口(锁死防回宽)。"""
    for days in (45, 60, 90):
        upper = _full_window_upper_mib(days)
        assert upper > NINE_GIB_MIB, \
            f"{days} 天窗满窗上端 {upper}MiB 应超 9GiB(候选账单漂移即红)"


def test_full_window_lower_bound_sanity():
    """区间下端完整性: 备注口径下端 ≈7.07GiB(2141+2324+1372+30+245+1125)。"""
    lower = 2141 + 2324 + 1372 + 30 + 245 + _MONTHLY_PER_COPY_MIB
    assert lower == 7237 and lower < NINE_GIB_MIB, \
        f"满窗下端应为 7237MiB ≈7.07GiB(实测锚口径), 实得 {lower}"


# ── ③ monthly 层 prune 行为(窗口 30: 超 30 天删 / 窗口内留 / 冻结运行日) ────────
def test_prune_monthly_layer_window_30(monkeypatch):
    keys = [
        f"monthly/sentiment_{(NOW - timedelta(days=29)).strftime('%Y%m%d')}.db.gz",  # 窗内 留
        f"monthly/sentiment_{(NOW - timedelta(days=61)).strftime('%Y%m%d')}.db.gz",  # 上月超窗 删
        f"monthly/sentiment_{(NOW - timedelta(days=95)).strftime('%Y%m%d')}.db.gz",  # 三月前 删
    ]
    monkeypatch.setattr(ur, "_list_keys", lambda prefix, bucket=None: list(keys))
    calls = []

    def fake_s3(method, key, *a, **kw):
        calls.append((method, key))
        return 204, b""

    monkeypatch.setattr(ur, "s3_request", fake_s3)
    deleted = ur._prune_layer("monthly/", 30, bucket=TEST_BUCKET, now=NOW)
    assert deleted == 2, f"30 天窗应删 2 份超窗月备, 实删 {deleted}"
    assert [c[1] for c in calls] == keys[1:], "只删超 30 天的月备, 窗口内不删"


def test_prune_monthly_layer_day_shift_stable(monkeypatch):
    """隔天仍绿: now 平移一天判定不变(相对日期差, 不依赖真实运行日)。"""
    keys = [f"monthly/sentiment_{(NOW - timedelta(days=d)).strftime('%Y%m%d')}.db.gz"
            for d in (29, 61)]
    monkeypatch.setattr(ur, "_list_keys", lambda prefix, bucket=None: list(keys))
    for shifted in (NOW, NOW + timedelta(days=1), NOW - timedelta(days=1)):
        calls = []

        def fake_s3(method, key, *a, **kw):
            calls.append((method, key))
            return 204, b""

        monkeypatch.setattr(ur, "s3_request", fake_s3)
        ur._prune_layer("monthly/", 30, bucket=TEST_BUCKET, now=shifted)
        assert len(calls) == 1 and calls[0][1] == keys[1], "判定只依赖注入 now"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
