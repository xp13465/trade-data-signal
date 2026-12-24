# -*- coding: utf-8 -*-
"""R2 免费额度护栏单测(2026-12-10, 任务书 /tmp/task-r2-capacity-guard-20261210.md 验收 2/3)。

全覆盖口径(任务书补充要点 5):
  1. 老账号两桶相加越界(单桶均未越界, 合计 crit)
  2. 单桶未越界但合计越界(合计 warn)
  3. 新桶(signal-backup2)单桶越界(crit)
  4. 均正常(全部 < warn → exit 0, 不发告警)
  5. 去重键同日只一条(同 key 同自然日第二轮 suppress)
  6. warn/crit 档位与退出码映射(8.6GB → warn/rc1; 9.1GB → crit/rc2)
  7. dry-run 零副作用(默认状态文件不写; 显式 --state-file 自测语义照常写)
  8. 测量失败 → rc 3 + 稳定键 r2_capacity_measure_fail|<date>(L60 家族)

测试纪律: 全部假数据注入(measure_fn 桩 + _notify 打桩), 不打网络/不发真通知;
运行日显式注入 now=(冻结, 不依赖 date.today())。
"""
import sys
from datetime import datetime
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import r2_capacity_guard as rcg  # noqa: E402

NOW = datetime(2026, 12, 10, 8, 7, 0)


def _fake_measure(gb_map: dict):
    """假测量桩: {'signal-backup': 3.9, 'signal-data': 1.61, 'signal-backup2': 7.889}。
    单位十进制 GB → bytes。缺桶 = 模拟测量失败(抛异常走 measure_fail 分支)。
    前缀拆分(#429 D2): backup/ 60% + pre-upload/ 40%(仅用于前缀级字节断言)。"""
    def fn(bucket):
        if bucket not in gb_map:
            raise RuntimeError(f"测量 {bucket} 失败 rc=2: ERROR list status=403")
        nbytes = int(gb_map[bucket] * 1e9)
        head = int(nbytes * 0.6)
        return {"bucket": bucket, "objs": 1000, "bytes": nbytes,
                "prefixes": {"backup/": {"objs": 600, "bytes": head},
                             "pre-upload/": {"objs": 400, "bytes": nbytes - head}}}
    return fn


class _NotifyRecorder:
    """_notify 桩: 记录 (subject, level, dedup_key), 可控返回值。"""
    def __init__(self, returns=True):
        self.calls = []
        self.returns = returns

    def __call__(self, repo, subject, body, level, dedup_key, dry_run):
        self.calls.append({"subject": subject, "level": level, "key": dedup_key,
                           "dry_run": dry_run})
        return self.returns


def _run(tmp_path, gb_map, state_file=None, dry_run=False, monkeypatch=None,
         notify_returns=True, now=NOW, warn=8.5, crit=9.0):
    rec = _NotifyRecorder(returns=notify_returns)
    if monkeypatch is not None:
        monkeypatch.setattr(rcg, "_notify", rec)
    rc = rcg.run(repo=tmp_path, dry_run=dry_run, warn_gb=warn, crit_gb=crit,
                 state_file=state_file, measure_fn=_fake_measure(gb_map), now=now)
    return rc, rec


def test_all_normal_no_alert(tmp_path, monkeypatch):
    """均正常: 全部 < warn → exit 0, 零告警, JSON/日志落盘。"""
    rc, rec = _run(tmp_path, {"signal-backup": 3.9, "signal-data": 1.61,
                              "signal-backup2": 7.889}, monkeypatch=monkeypatch)
    assert rc == 0 and rec.calls == []
    j = tmp_path / "data/logs/r2_capacity_guard_202612.json"
    entry = __import__("json").loads(j.read_text())["2026-12-10"]
    assert entry["exit_code"] == 0
    assert abs(entry["accounts"]["old"]["gb"] - 5.51) < 0.001
    assert entry["accounts"]["new"]["level"] == "ok"
    assert (tmp_path / "data/logs/r2_capacity_guard_202612.log").is_file()


def test_measure_bucket_parses_prefixes_and_fails_loudly(tmp_path, monkeypatch):
    """measure_bucket: 正常解析 prefixes; 输出缺 prefixes / 负值 ⇒ RuntimeError(fail-visible)。"""
    import json as _json

    class _R:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run_factory(payload):
        def _run(cmd, **kw):
            out = Path(cmd[3])
            out.write_text(_json.dumps(payload), encoding="utf-8")
            return _R()
        return _run

    # 正常: prefixes 落 {前缀: {objs, bytes}}(只保留这两键, 不夹带 mmin/mmax)
    monkeypatch.setattr(rcg.subprocess, "run", fake_run_factory({
        "total_bytes": 1000, "total_objs": 3,
        "prefixes": {"backup/": {"objs": 2, "bytes": 900, "mmin": "x", "mmax": "y"},
                     "pre-upload/": {"objs": 1, "bytes": 100}}}))
    row = rcg.measure_bucket("signal-backup2", tmp_path, tmp_path)
    assert row["bytes"] == 1000 and row["objs"] == 3
    assert row["prefixes"] == {"backup/": {"objs": 2, "bytes": 900},
                               "pre-upload/": {"objs": 1, "bytes": 100}}

    # 缺 prefixes ⇒ 抛错(不能静默降级成空前缀)
    monkeypatch.setattr(rcg.subprocess, "run", fake_run_factory(
        {"total_bytes": 10, "total_objs": 1}))
    try:
        rcg.measure_bucket("signal-backup2", tmp_path, tmp_path)
    except RuntimeError as e:
        assert "prefixes" in str(e)
    else:
        raise AssertionError("缺 prefixes 必须抛 RuntimeError(fail-visible)")

    # 前缀负值 ⇒ 抛错
    monkeypatch.setattr(rcg.subprocess, "run", fake_run_factory({
        "total_bytes": 10, "total_objs": 1,
        "prefixes": {"backup/": {"objs": 1, "bytes": -1}}}))
    try:
        rcg.measure_bucket("signal-backup2", tmp_path, tmp_path)
    except RuntimeError as e:
        assert "负值" in str(e)
    else:
        raise AssertionError("前缀负值必须抛 RuntimeError")


def test_json_prefixes_and_samples_multi_slot(tmp_path, monkeypatch):
    """#429 D2: 月 JSON 存前缀级字节(>0), 同日 08:07/20:55 两点进 samples(基准行=首点)。"""
    import json as _json
    gb_day = {"signal-backup": 3.9, "signal-data": 1.61, "signal-backup2": 7.889}
    rc1, _ = _run(tmp_path, gb_day, monkeypatch=monkeypatch)
    assert rc1 == 0
    j = tmp_path / "data/logs/r2_capacity_guard_202612.json"
    entry = _json.loads(j.read_text())["2026-12-10"]
    # ① 前缀级字节: 顶层 {桶: {前缀: 字节}} + 桶行内 {前缀: {objs, bytes}}
    assert entry["prefixes"]["signal-backup2"]["backup/"] > 0
    assert entry["prefixes"]["signal-backup2"]["pre-upload/"] > 0
    assert entry["buckets"]["signal-backup2"]["prefixes"]["backup/"]["bytes"] > 0
    assert sum(v for v in entry["prefixes"]["signal-backup2"].values()) \
        == entry["buckets"]["signal-backup2"]["bytes"], "前缀和必须等于桶总量"
    # ② 同日 20:55 第二点: 仍只一条日期键, samples 按时刻存两点, 基准行保持首点
    gb_eve = {"signal-backup": 3.9, "signal-data": 1.61, "signal-backup2": 8.05}
    rc2, _ = _run(tmp_path, gb_eve, monkeypatch=monkeypatch,
                  now=datetime(2026, 12, 10, 20, 55, 0))
    assert rc2 == 0
    month = _json.loads(j.read_text())
    assert set(month) == {"2026-12-10"}, "同日多时点只占一条日期键"
    entry = month["2026-12-10"]
    assert [s["slot"] for s in entry["samples"]] == ["08:07", "20:55"]
    assert entry["taken_at"].endswith("08:07:00"), "基准行 = 当日首点(08:07)"
    assert abs(entry["accounts"]["new"]["gb"] - 7.889) < 0.001
    assert abs(entry["samples"][1]["accounts"]["new"]["gb"] - 8.05) < 0.001
    assert entry["samples"][1]["prefixes"]["signal-backup2"]["backup/"] > 0


def test_json_legacy_day_entry_upgraded(tmp_path, monkeypatch):
    """旧格式(每日一条无 samples)当天升级: 原行降级为首点保留, 新时点带 prefixes 追加。"""
    import json as _json
    j = tmp_path / "data/logs/r2_capacity_guard_202612.json"
    j.parent.mkdir(parents=True)
    j.write_text(_json.dumps({"2026-12-10": {
        "taken_at": "2026-12-10T08:07:03", "warn_gb": 8.5, "crit_gb": 9.0,
        "dry_run": False,
        "buckets": {"signal-backup2": {"objs": 1, "bytes": int(8.0e9)}},
        "accounts": {"old": {"gb": 1.0, "level": "ok"},
                     "new": {"gb": 8.0, "level": "ok"}},
        "alerts": [], "exit_code": 0}}, ensure_ascii=False), encoding="utf-8")
    gb = {"signal-backup": 3.9, "signal-data": 1.61, "signal-backup2": 8.05}
    rc, _ = _run(tmp_path, gb, monkeypatch=monkeypatch,
                 now=datetime(2026, 12, 10, 20, 55, 0))
    assert rc == 0
    entry = _json.loads(j.read_text())["2026-12-10"]
    assert [s["slot"] for s in entry["samples"]] == ["08:07", "20:55"]
    assert entry["taken_at"] == "2026-12-10T08:07:03", "旧基准行(首点)必须保留"
    assert entry["samples"][0]["prefixes"] == {}, "旧行无前缀数据 ⇒ 置空, 不伪造"
    assert entry["samples"][1]["prefixes"]["signal-backup2"]["backup/"] > 0


def test_old_account_sum_crit_each_bucket_under(tmp_path, monkeypatch):
    """单桶未越界但两桶合计越界: 4.6+4.5=9.1GB ≥ crit → 老账号 crit, rc=2。"""
    rc, rec = _run(tmp_path, {"signal-backup": 4.6, "signal-data": 4.5,
                              "signal-backup2": 1.0}, monkeypatch=monkeypatch)
    assert rc == 2
    assert len(rec.calls) == 1 and rec.calls[0]["level"] == "crit"
    assert rec.calls[0]["key"] == "r2_capacity_old_crit|2026-12-10"


def test_old_account_sum_warn(tmp_path, monkeypatch):
    """合计 warn(未到 crit): 4.3+4.3=8.6GB → warn 档, rc=1(验收 8.6GB 用例)。"""
    rc, rec = _run(tmp_path, {"signal-backup": 4.3, "signal-data": 4.3,
                              "signal-backup2": 1.0}, monkeypatch=monkeypatch)
    assert rc == 1
    assert rec.calls[0]["level"] == "warn"
    assert rec.calls[0]["key"] == "r2_capacity_old_warn|2026-12-10"
    assert "8.60GB" in rec.calls[0]["subject"]
    assert "老账号(2 桶合计)" in rec.calls[0]["subject"]


def test_new_bucket_single_crit(tmp_path, monkeypatch):
    """新桶单桶越界: signal-backup2 = 9.1GB → 新账号 crit, rc=2(验收 9.1GB 用例)。"""
    rc, rec = _run(tmp_path, {"signal-backup": 3.0, "signal-data": 1.0,
                              "signal-backup2": 9.1}, monkeypatch=monkeypatch)
    assert rc == 2
    assert rec.calls[0]["key"] == "r2_capacity_new_crit|2026-12-10"
    assert rec.calls[0]["level"] == "crit"


def test_dedup_same_day_only_one(tmp_path, monkeypatch):
    """去重: 同 key 同自然日第二轮 suppress(只产生一条); 次日新键可再发。"""
    gb = {"signal-backup": 4.6, "signal-data": 4.5, "signal-backup2": 1.0}
    state = tmp_path / "st.json"
    rc1, rec1 = _run(tmp_path, gb, state_file=state, monkeypatch=monkeypatch)
    assert rc1 == 2 and len(rec1.calls) == 1
    rc2, rec2 = _run(tmp_path, gb, state_file=state, monkeypatch=monkeypatch)
    assert rc2 == 2 and rec2.calls == [], "同日第二轮必须被去重抑制"
    # 次日: 同账号同档位, 键换日期 → 可再发
    rc3, rec3 = _run(tmp_path, gb, state_file=state, monkeypatch=monkeypatch,
                     now=datetime(2026, 12, 11, 8, 7, 0))
    assert rc3 == 2 and len(rec3.calls) == 1
    assert rec3.calls[0]["key"] == "r2_capacity_old_crit|2026-12-11"


def test_dedup_send_fail_no_occupy(tmp_path, monkeypatch):
    """发送失败不落签(P1-1): 下轮重试可再发。"""
    gb = {"signal-backup": 4.6, "signal-data": 4.5, "signal-backup2": 1.0}
    state = tmp_path / "st.json"
    rc1, rec1 = _run(tmp_path, gb, state_file=state, monkeypatch=monkeypatch,
                     notify_returns=False)
    assert rc1 == 4, "告警未真发出 → rc=4(下轮重试)"
    rc2, rec2 = _run(tmp_path, gb, state_file=state, monkeypatch=monkeypatch)
    assert len(rec2.calls) == 1, "上轮未落签, 本轮必须重发"


def test_dry_run_default_state_zero_side_effect(tmp_path, monkeypatch):
    """dry-run 零副作用: 不写默认状态文件(data/alerts/... 不存在); 显式 state-file 照写。"""
    gb = {"signal-backup": 4.6, "signal-data": 4.5, "signal-backup2": 1.0}
    rc, _ = _run(tmp_path, gb, dry_run=True, monkeypatch=monkeypatch)
    assert rc == 2
    assert not (tmp_path / "data/alerts/r2_capacity_guard_state.json").exists(), \
        "dry-run 不得写默认状态文件"
    # 显式 --state-file = 自测意图, dry-run 也写(供验证去重)
    st = tmp_path / "selftest.json"
    rc2, rec2 = _run(tmp_path, gb, dry_run=True, state_file=st, monkeypatch=monkeypatch)
    assert rc2 == 2 and len(rec2.calls) == 1 and rec2.calls[0]["dry_run"] is True
    rc3, rec3 = _run(tmp_path, gb, dry_run=True, state_file=st, monkeypatch=monkeypatch)
    assert rec3.calls == [], "显式状态文件 + dry-run 也要验证同日去重生效"


def test_measure_fail_rc3_stable_key(tmp_path, monkeypatch):
    """测量失败 → rc=3 + 稳定键 r2_capacity_measure_fail|<date>(L60 家族)。"""
    rec = _NotifyRecorder()
    monkeypatch.setattr(rcg, "_notify", rec)
    rc = rcg.run(repo=tmp_path, dry_run=False, warn_gb=8.5, crit_gb=9.0,
                 state_file=None, measure_fn=_fake_measure({}), now=NOW)
    assert rc == 3
    assert len(rec.calls) == 1 and rec.calls[0]["key"] == "r2_capacity_measure_fail|2026-12-10"
    assert rec.calls[0]["level"] == "crit"


def test_judge_pure_thresholds():
    """judge 纯函数: 边界值 8.499/8.5/8.99/9.0 十进制 GB 精确判档。"""
    def rows(old_gb, new_gb):
        return [
            {"bucket": "signal-backup", "objs": 1, "bytes": int(old_gb * 5e8)},
            {"bucket": "signal-data", "objs": 1, "bytes": int(old_gb * 5e8)},
            {"bucket": "signal-backup2", "objs": 1, "bytes": int(new_gb * 1e9)},
        ]
    assert judge_level(rows(8.499, 1.0), "old") == "ok"     # 老账号合计 8.499 GB
    assert judge_level(rows(8.5, 1.0), "old") == "warn"     # 8.50 GB(含边界)
    assert judge_level(rows(8.99, 1.0), "old") == "warn"    # 8.99 GB
    assert judge_level(rows(9.0, 1.0), "old") == "crit"     # 9.00 GB(含边界)
    assert judge_level(rows(1.0, 1.0), "new") == "ok"
    assert judge_level(rows(1.0, 8.5), "new") == "warn"
    assert judge_level(rows(1.0, 9.0), "new") == "crit"


def judge_level(bucket_rows, account):
    return {r["account"]: r for r in rcg.judge(bucket_rows)}[account]["level"]


def test_cli_threshold_validation(tmp_path, monkeypatch):
    """CLI: crit-gb <= warn-gb 参数错误 → rc=2( argparse 路径不误发)。"""
    rec = _NotifyRecorder()
    monkeypatch.setattr(rcg, "_notify", rec)
    monkeypatch.setattr("sys.argv", ["r2_capacity_guard.py", "--crit-gb", "8.0",
                                     "--warn-gb", "8.5", "--repo", str(tmp_path)])
    assert rcg.main() == 2 and rec.calls == []


# ── unit 安装包 / 生成源 / 云上快照 三方 byte-parity(L59 登记面 + exec-watch 同款) ──
ROOT = Path(__file__).resolve().parent.parent.parent
DOC = ROOT / "docs/deploy/systemd-units-20260912.md"
SNAP = ROOT / "docs/deploy/systemd-units-cloud-snapshot.txt"
INSTALL_DIR = ROOT / "ops/r2-guard/install"
GUARD_SERVICE = "trade-r2-capacity-guard.service"
GUARD_TIMER = "trade-r2-capacity-guard.timer"


def test_unit_byte_parity_doc_snapshot_install():
    """doc §2.47 生成源 render == 安装包 == 云上快照段(逐字节);缺一即 FAIL。"""
    import gen_systemd_units as gsu
    order, units = gsu.parse_units(str(DOC))
    for name in (GUARD_SERVICE, GUARD_TIMER):
        assert name in units, f"{name} 不在生成源"
        expected = gsu.render_unit(units[name]).encode()
        assert (INSTALL_DIR / name).read_bytes() == expected, \
            f"{name} 安装包与生成源不一致(改字段改 doc §2.47 再重渲染)"
        snap_bytes = SNAP.read_bytes()
        assert snap_bytes.count(f"@@@FILE:{name}\n".encode()) == 1, f"快照缺/重复 {name}"
        after = snap_bytes.split(f"@@@FILE:{name}\n".encode(), 1)[1]
        assert after.startswith(expected), f"{name} 快照段与生成源不一致"


def test_unit_registry_and_key_fields():
    """CLOUD_MANAGED_UNITS 含本对 unit;timer 08:07 + 20:55/Asia/Shanghai;service 关键值。"""
    import gen_schedule_stats as gss
    assert GUARD_SERVICE in gss.CLOUD_MANAGED_UNITS
    assert GUARD_TIMER in gss.CLOUD_MANAGED_UNITS
    assert not ({r["unit"] for r in gss.UNIT_REGISTRY} & {GUARD_SERVICE, GUARD_TIMER}), \
        "护栏属云上专属族, 不入 UNIT_REGISTRY(防污染执行统计)"
    svc = (INSTALL_DIR / GUARD_SERVICE).read_text(encoding="utf-8")
    assert "ExecStart=/home/ubuntu/code/trade-data/.venv/bin/python " \
           "/home/ubuntu/code/trade-data/scripts/r2_capacity_guard.py" in svc
    assert "TimeoutStartSec=1200" in svc, "外层 1200s(内层 3×300+120, 留梯度, L55)"
    assert "SuccessExitStatus=0 1 2" in svc, "数据档位 warn/crit 不算单元失败"
    tmr = (INSTALL_DIR / GUARD_TIMER).read_text(encoding="utf-8")
    assert "OnCalendar=*-*-* 08:07:00 Asia/Shanghai" in tmr
    # #429 D2: 20:55 = 盘后备份(21:00)前测日内峰值, 与 08:07 盘后低点成对
    assert "OnCalendar=*-*-* 20:55:00 Asia/Shanghai" in tmr
    assert f"Unit={GUARD_SERVICE}" in tmr


if __name__ == "__main__":
    import inspect
    for name, fn in list(globals().items()):
        if name.startswith("test_") and inspect.isfunction(fn):
            import pytest
            pytest.main([__file__, "-q"])
            break
