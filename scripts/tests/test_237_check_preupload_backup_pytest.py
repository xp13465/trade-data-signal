# -*- coding: utf-8 -*-
"""test_237_check_preupload_backup_pytest.py — #237 D③ 观测点(check_preupload_backup.py)static-only 单测。

覆盖(对应设计文 §4.0 D③ / §5.1 改点 5 / §5.2 验收 6「门控」):
  ① 判定口径纯函数: parse_log_lines / judge 四分支(NO_RUN / failed!=0 / 护栏空转 / OK);
  ② landed 计数通道: count_landed 先探针(非 200 ⇒ 抛错 ⇒ 上层 exit 2, 不把网络抖动
     误判成「护栏空转」假 FAIL);探针 200 ⇒ 走 _list_keys 全量分页;
  ③ 端到端 --dump dry: 构造样本 → rc/stdout 判定正确;无 --notify ⇒ 零外发(ZeroOutboundTrap);
     有 --notify ⇒ 只调 do_notify(测试内打桩, 不发真告警, §18 L48);
  ④ 看门狗不回归: 判定用的正则**只认** `备份 N/M 已备份 …` 进度行, **不认** `[N/M] …(sizeB)`
     形态(否则会污染 r2_upload_async.sh 的低速判据, 见 §4.5)。
零网络 / 零外发: 全部 R2 与 notify 打桩。
"""
from __future__ import annotations

import json
import sys

import pytest

import check_preupload_backup as cpb  # noqa: E402 (conftest 已注入 scripts/ 到 sys.path)

from _zero_outbound import ZeroOutboundTrap  # noqa: E402


# ── ① 日志解析(纯函数)────────────────────────────────────────────────────────
def test_parse_log_lines_sums():
    lines = [
        "[index] 备份 64/256 已备份 60 跳过 4",
        "[index] 备份完成 copied=60 skipped=4 failed=0",
        "[nav] 备份完成 copied=192 skipped=0 failed=3",
        "无关行 备份完成 copied=x skipped=y failed=z",
        "[nav] 备份 128/256 已备份 100 跳过 28",
    ]
    st = cpb.parse_log_lines(lines)
    assert st == {"runs": 2, "copied": 252, "skipped": 4, "failed": 3, "exceptions": 0, "candidates": 256}


def test_parse_log_lines_empty_is_zero():
    assert cpb.parse_log_lines([]) == {"runs": 0, "copied": 0, "skipped": 0,
                                       "failed": 0, "exceptions": 0, "candidates": 0}


# ── ② judge 四分支 ──────────────────────────────────────────────────────────
def test_judge_no_run_never_alarms():
    rc, verdict, _ = cpb.judge(0, cpb.parse_log_lines([]))
    assert (rc, verdict) == (0, "NO_RUN")


def test_judge_failed_positive_fails():
    rc, verdict, msg = cpb.judge(5, cpb.parse_log_lines(["[a] 备份完成 copied=5 skipped=0 failed=2"]))
    assert rc == 1 and verdict == "FAIL" and "failed=2" in msg


def test_judge_failed_minus_one_fails():
    """异常早退路径打的是 failed=-1(见 upload_r2 调用点 except);它不是「0 失败」。"""
    rc, verdict, _ = cpb.judge(0, cpb.parse_log_lines(["[a] 备份完成 copied=0 skipped=0 failed=-1"]))
    assert rc == 1 and verdict == "FAIL"


def test_judge_empty_spin_fails():
    """护栏空转: 日志自称备了 64 个, 备份桶零对象 ⇒ FAIL(§5.2-7 不许只看日志自证)。"""
    rc, verdict, msg = cpb.judge(0, cpb.parse_log_lines(["[a] 备份 64/256 已备份 64 跳过 0",
                                                         "[a] 备份完成 copied=64 skipped=0 failed=0"]))
    assert rc == 1 and verdict == "FAIL" and "空转" in msg


def test_judge_progress_only_is_no_run_not_false_alarm():
    """只有进度行(无 完成 行)= 在飞/未跑 ⇒ NO_RUN, 不报(防 15min 周期撞在飞窗口假 FAIL)。"""
    rc, verdict, _ = cpb.judge(0, cpb.parse_log_lines(["[a] 备份 64/256 已备份 0 跳过 0"]))
    assert (rc, verdict) == (0, "NO_RUN")


def test_judge_all_new_keys_no_alarm():
    """首次全量: 候选 256 但源侧全 404(无备份必要)⇒ copied=skipped=0, landed=0 ⇒ OK。"""
    stat = cpb.parse_log_lines(["[nav] 备份 64/256 已备份 0 跳过 0",
                                "[nav] 备份完成 copied=0 skipped=0 failed=0"])
    rc, verdict, _ = cpb.judge(0, stat)
    assert (rc, verdict) == (0, "OK")


def test_judge_skip_all_is_ok():
    """全减量跳过(copied=0 但 candidates>0) + landed>0 ⇒ OK(不是空转)。"""
    stat = cpb.parse_log_lines(["[a] 备份 64/256 已备份 0 跳过 256",
                                "[a] 备份完成 copied=0 skipped=256 failed=0"])
    rc, verdict, _ = cpb.judge(256, stat)
    assert (rc, verdict) == (0, "OK")


def test_judge_equivalent_encoding_skip_all_is_ok():
    """G15(2026-12-03): 仅换存储编码(明文↔gzip, 内容与本地源一致)整轮跳过备份 ⇒
    copied=0 skipped=103 landed=0 是正确状态, 不许判「护栏空转」。"""
    stat = cpb.parse_log_lines(["[trade-sim] 备份 103/103 已备份 0 跳过 103",
                                "[trade-sim] 备份完成 copied=0 skipped=103 failed=0"])
    rc, verdict, _ = cpb.judge(0, stat)
    assert (rc, verdict) == (0, "OK")


def test_judge_normal_ok():
    stat = cpb.parse_log_lines(["[a] 备份 64/256 已备份 60 跳过 4",
                                "[a] 备份完成 copied=60 skipped=4 failed=0"])
    rc, verdict, _ = cpb.judge(64, stat)
    assert (rc, verdict) == (0, "OK")


# ── ③ landed 计数通道(探针防假 FAIL)────────────────────────────────────────────
class _FakeUR:
    BACKUP_BUCKET = "bkt-backup-test237"

    def __init__(self, probe_status=200, keys=()):
        self.probe_status = probe_status
        self.keys = list(keys)
        self.calls = []

    def s3_request(self, method, key, query="", bucket=None, **kw):
        self.calls.append((method, key, query, bucket))
        return (self.probe_status, b"<ListBucketResult/>")

    def _list_keys(self, prefix, bucket=None):
        assert prefix.startswith("pre-upload/")
        return list(self.keys)


def test_count_landed_probe_failure_raises():
    """R2 不可达 ⇒ 抛错(上层 exit 2 无法判定), 绝不静默返回 0 触发假「护栏空转」。"""
    with pytest.raises(RuntimeError, match="LIST 探针失败"):
        cpb.count_landed(_FakeUR(probe_status=503), "20261010")


def test_count_landed_ok_counts_keys():
    ur = _FakeUR(probe_status=200, keys=["pre-upload/20261010/a", "pre-upload/20261010/b"])
    assert cpb.count_landed(ur, "20261010") == 2
    assert ur.calls[0][2].startswith("list-type=2&prefix=")   # 探针真的打了 LIST


# ── ④ 端到端 --dump dry(零外发)───────────────────────────────────────────────
def _dump(tmp_path, landed, lines):
    p = tmp_path / "dump.json"
    p.write_text(json.dumps({"landed": landed, "log_lines": lines}), encoding="utf-8")
    return str(p)


def test_dump_end_to_end_no_run(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["check_preupload_backup.py", "--dump", _dump(tmp_path, 0, [])])
    with ZeroOutboundTrap() as trap:
        rc = cpb.main()
    assert rc == 0
    assert trap.hits == []


def test_dump_end_to_end_fail_and_no_notify_without_flag(tmp_path, monkeypatch):
    dump = _dump(tmp_path, 0, ["[a] 备份完成 copied=64 skipped=0 failed=0"])
    monkeypatch.setattr(sys, "argv", ["check_preupload_backup.py", "--dump", dump])
    called = []
    monkeypatch.setattr(cpb, "do_notify", lambda *a, **k: called.append(a) or True)
    with ZeroOutboundTrap() as trap:
        rc = cpb.main()
    assert rc == 1
    assert called == []          # 无 --notify ⇒ 绝不外发
    assert trap.hits == []


def test_dump_end_to_end_notify_flag_calls_stub(tmp_path, monkeypatch):
    dump = _dump(tmp_path, 0, ["[a] 备份完成 copied=64 skipped=0 failed=0"])
    monkeypatch.setattr(sys, "argv",
                        ["check_preupload_backup.py", "--dump", dump, "--notify"])
    called = []
    monkeypatch.setattr(cpb, "do_notify", lambda *a, **k: called.append(a) or True)
    with ZeroOutboundTrap() as trap:
        rc = cpb.main()
    assert rc == 1 and len(called) == 1
    assert trap.hits == []       # do_notify 已打桩 ⇒ 零真实外发


def test_dump_bad_json_returns_2(tmp_path, monkeypatch):
    p = tmp_path / "bad.json"
    p.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["check_preupload_backup.py", "--dump", str(p)])
    assert cpb.main() == 2


# ── ⑤ 看门狗不回归: 进度行正则不撞低速判据形态 ────────────────────────────────
def test_progress_regex_does_not_match_watchdog_bracket_form():
    assert cpb._RE_PROG.search("[fund-nav] 备份 64/256 已备份 60 跳过 4") is not None
    assert cpb._RE_PROG.search("[fund-nav] [64/256] (1234B)") is None
    assert cpb._RE_DONE.search("[fund-nav] [64/256] (1234B)") is None


# ── ⑥ 挂载点存在(schedule_monitor 子进程调用, 同 check_s06_freshness 先例)─────
def test_wired_into_schedule_monitor():
    from pathlib import Path
    sm = (Path(__file__).absolute().parent.parent / "schedule_monitor.sh").read_text(encoding="utf-8")
    assert "check_preupload_backup.py" in sm
    i = sm.index("check_preupload_backup.py")
    seg = sm[i - 260:i + 700]
    assert '"--notify"' in seg and "capture_output=True" in seg and "timeout=" in seg
    assert '"/tmp"' not in seg   # 不落 /tmp 日志


# ── ⑦ P2(2026-11-30): 失败文件清单前置(200 字符截断下仍可见 key)──────────────
def _event_lines(day, run_id, label, key=None, stage="PUT", detail="status=429", failed=1):
    lines = [f"=== {label} 开始 {day[:4]}-{day[4:6]}-{day[6:]} 00:07:02 ===",
             f"[{label}] 备份开始 day={day} run_id={run_id}"]
    if key:
        lines.append(f"[{label}] ⚠ 备份失败样本 {key} [{stage}] {detail}")
    lines.append(f"[{label}] 备份完成 copied=176 skipped=0 failed={failed}")
    return lines


def _scan(tmp_path, *files):
    logs = tmp_path / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    for name, lines in files:
        (logs / name).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return cpb.scan_today_logs(logs, "20261130")


def test_p2_failure_key_in_first_200_chars(tmp_path):
    """P2: FAIL 消息前 200 字符内可见失败 key(旧版 key 在尾部 JSON, 被 200 字符截断吃掉)。"""
    stat = _scan(tmp_path, ("etf.log", _event_lines("20261130", "r1", "etf-hist",
                                                    "etf/589050-all.json")))
    rc, verdict, msg, active, _audit = cpb.evaluate(100, stat, day="20261130")
    assert (rc, verdict) == (1, "FAIL")
    assert "etf/589050-all.json" in msg[:200]
    assert msg.startswith("失败文件=")
    assert "failed=" in msg                      # 计数在 key 之后
    assert active and active[0]["run_id"] == "r1"


def test_p2_lists_at_most_three_keys_plus_more(tmp_path):
    """P2: 超过 3 个失败 key 时只列前 3 个 +N, 不把消息头部撑爆。"""
    keys = [f"data/k{i}.json" for i in range(5)]
    lines = ["=== etf-hist 开始 2026-11-30 00:07:02 ===",
             "[etf-hist] 备份开始 day=20261130 run_id=r1"]
    lines += [f"[etf-hist] ⚠ 备份失败样本 {k} [PUT] status=429" for k in keys]
    lines.append("[etf-hist] 备份完成 copied=0 skipped=0 failed=5")
    stat = _scan(tmp_path, ("etf.log", lines))
    _, _, msg, _, _audit = cpb.evaluate(0, stat, day="20261130")
    head = msg.split(" 备份失败 ")[0]
    assert "data/k0.json" in head and "data/k1.json" in head and "data/k2.json" in head
    assert "data/k3.json" not in head
    assert "+2" in head


def test_p2_no_failure_text_unchanged(tmp_path):
    """P2: 无失败时文案不带「失败文件=」前缀(不改变正常 OK 输出)。"""
    stat = _scan(tmp_path, ("ok.log", ["=== etf-hist 开始 2026-11-30 00:07:02 ===",
                                       "[etf-hist] 备份开始 day=20261130 run_id=r2",
                                       "[etf-hist] 备份完成 copied=10 skipped=0 failed=0"]))
    rc, verdict, msg, _, _audit = cpb.evaluate(10, stat, day="20261130")
    assert (rc, verdict) == (0, "OK")
    assert not msg.startswith("失败文件=")


# ── ⑧ P3(2026-11-30): 历史事件 ack 核销 + TTL 降级 ─────────────────────────
def test_p3_old_event_expired_is_ok_and_audited(tmp_path):
    """用例 1: 冻结运行日 20261130 + 10-21 事件(>14 天)+ 未 ack ⇒ OK, 含「历史已过期」。"""
    stat = _scan(tmp_path, ("etf.log", _event_lines("20261021", "r-old", "etf-hist",
                                                    "etf/589050-all.json")),
                 ("ok.log", _event_lines("20261130", "r-today", "nav", failed=0)))
    rc, verdict, msg, active, audit = cpb.evaluate(100, stat, day="20261130", ttl_days=14)
    assert (rc, verdict) == (0, "OK")
    assert "历史已过期(仅审计)" in msg              # 首行只带计数(不灌 JSON 进 15min 日志)
    assert "etf/589050-all.json" in json.dumps(audit, ensure_ascii=False)  # 全量审计另列
    assert active == []


def test_p3_recent_unacked_event_still_fails(tmp_path):
    """用例 2: 冻结 20261130 + 11-29 事件(<14 天)+ 未 ack ⇒ FAIL。"""
    stat = _scan(tmp_path, ("etf.log", _event_lines("20261129", "r-new", "etf-hist",
                                                    "etf/589050-all.json")))
    rc, verdict, msg, _, _audit = cpb.evaluate(100, stat, day="20261130", ttl_days=14)
    assert (rc, verdict) == (1, "FAIL")
    assert "etf/589050-all.json" in msg[:200]


def test_p3_acked_event_is_ok_and_audited(tmp_path):
    """用例 3: 同一 11-29 事件 + ack ⇒ OK, 含「历史已核销」。"""
    stat = _scan(tmp_path, ("etf.log", _event_lines("20261129", "r-new", "etf-hist",
                                                    "etf/589050-all.json")),
                 ("ok.log", _event_lines("20261130", "r-today", "nav", failed=0)))
    ack = [{"day": "20261129", "run_id": "r-new", "label": "etf-hist",
            "key": "etf/589050-all.json", "acked_at": "2026-11-30T10:00:00",
            "reason": "瞬时 429"}]
    rc, verdict, msg, _, audit = cpb.evaluate(100, stat, day="20261130", ttl_days=14, ack=ack)
    assert (rc, verdict) == (0, "OK")
    assert "历史已核销" in msg
    assert "etf/589050-all.json" in json.dumps(audit, ensure_ascii=False)


def test_p3_new_today_event_still_fails_with_key(tmp_path):
    """用例 4: 新增当日事件 ⇒ FAIL 且 msg[:200] 含新 key。"""
    stat = _scan(tmp_path, ("etf.log", _event_lines("20261130", "r-today", "etf-hist",
                                                    "etf/512200-all.json")))
    rc, verdict, msg, _, _audit = cpb.evaluate(100, stat, day="20261130")
    assert (rc, verdict) == (1, "FAIL")
    assert "etf/512200-all.json" in msg[:200]


def test_p3_ttl_boundary_and_disable(tmp_path):
    """TTL 边界: cutoff 当日(11-16)不算过期仍 FAIL; 早一天(11-15)过期 OK; TTL<=0 关闭降级。"""
    stat = _scan(tmp_path / "a", ("etf.log", _event_lines("20261116", "r-b", "etf-hist",
                                                          "etf/589050-all.json")))
    assert cpb.evaluate(1, stat, day="20261130", ttl_days=14)[0] == 1
    stat2 = _scan(tmp_path / "b", ("etf.log", _event_lines("20261115", "r-b", "etf-hist",
                                                           "etf/589050-all.json")))
    assert cpb.evaluate(1, stat2, day="20261130", ttl_days=14)[0] == 0
    assert cpb.evaluate(1, stat2, day="20261130", ttl_days=0)[0] == 1


@pytest.mark.parametrize("day", ["20261130", "20261201"])
def test_p3_ttl_stable_across_next_day(tmp_path, day):
    """隔天仍绿(L51): 同一批历史日志在 11-30 与 12-01 两个冻结运行日判定一致(全过期 ⇒ OK)。"""
    stat = _scan(tmp_path, ("etf.log", _event_lines("20261021", "r-old", "etf-hist",
                                                    "etf/589050-all.json")),
                 ("ok.log", _event_lines("20261130", "r-today", "nav", failed=0)))
    rc, verdict, _, _, _audit = cpb.evaluate(100, stat, day=day, ttl_days=14)
    assert (rc, verdict) == (0, "OK")


def test_p3_ack_requires_key_match(tmp_path):
    """ack 条目 key 不匹配(误写别的 key)不得核销该事件。"""
    stat = _scan(tmp_path, ("etf.log", _event_lines("20261129", "r-new", "etf-hist",
                                                    "etf/589050-all.json")))
    ack = [{"day": "20261129", "run_id": "r-new", "label": "etf-hist",
            "key": "etf/WRONG.json"}]
    assert cpb.evaluate(100, stat, day="20261130", ttl_days=14, ack=ack)[0] == 1


def test_p3_ack_file_missing_and_malformed(tmp_path):
    """ack 文件缺失=空台账(不报错); 损坏 ⇒ 返回错误提示并按空台账继续(告警仍会响)。"""
    missing = tmp_path / "nope.json"
    assert cpb._load_ack(missing) == ([], None)
    bad = tmp_path / "bad.json"
    bad.write_text("{oops", encoding="utf-8")
    entries, err = cpb._load_ack(bad)
    assert entries == [] and "ack 台账不可用" in err
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"acks": [{"day": "20261129"}]}), encoding="utf-8")
    assert cpb._load_ack(good)[0] == [{"day": "20261129"}]


def test_p3_main_passes_fingerprint_dedup_key(tmp_path, monkeypatch):
    """主入口 --notify: dedup key 带未核销事件指纹(事件集合变化立即重计窗)。"""
    import types
    repo = tmp_path / "repo"
    (repo / "data" / "logs").mkdir(parents=True)
    stat = {
        "runs": 1, "copied": 176, "skipped": 0, "failed": 0, "exceptions": 0,
        "candidates": 176, "current_failures": [], "undated_failures": [],
        "undated_runs": 0, "log_errors": [], "prior_undated_successes": [],
        "historical_failures": [{"day": "20261129", "run_id": "r-new", "label": "etf-hist",
                                 "source": "etf.log", "line": 1,
                                 "stat": {"failed": 1, "exceptions": 0},
                                 "samples": ["[etf-hist] ⚠ 备份失败样本 "
                                             "etf/589050-all.json [PUT] status=429"]}],
    }
    monkeypatch.setitem(sys.modules, "upload_r2", types.SimpleNamespace(BACKUP_BUCKET="b"))
    monkeypatch.setattr(cpb, "count_landed", lambda ur, day: 176)
    monkeypatch.setattr(cpb, "scan_today_logs", lambda logs_dir, day: dict(stat))
    sent = []
    monkeypatch.setattr(cpb, "do_notify", lambda *a, **k: sent.append(k) or True)
    monkeypatch.setattr(sys, "argv", ["check_preupload_backup.py", "--repo", str(repo),
                                      "--day", "20261130", "--notify"])
    with ZeroOutboundTrap() as trap:
        assert cpb.main() == 1 and trap.hits == []
    assert len(sent) == 1
    assert sent[0]["dedup_key"].startswith("preupload_backup_fail:")
    assert len(sent[0]["dedup_key"].split(":")[1]) == 8


def test_p3_dedup_fingerprint_tracks_event_set(tmp_path):
    """dedup key 带未核销事件指纹: 同一集合稳定, 事件集合变化即换 key。"""
    stat = _scan(tmp_path, ("etf.log", _event_lines("20261129", "r-new", "etf-hist",
                                                    "etf/589050-all.json")))
    _, _, _, active, _audit = cpb.evaluate(100, stat, day="20261130")
    key1 = cpb._fingerprint(active)
    assert key1.startswith("preupload_backup_fail:") and len(key1.split(":")[1]) == 8
    assert cpb._fingerprint(list(active)) == key1
    more = active + [{"day": "20261128", "run_id": "r-x", "label": "x", "samples": []}]
    assert cpb._fingerprint(more) != key1


def test_p3_main_consumes_ack_and_ttl_flags(tmp_path, monkeypatch):
    """主入口非 dump 路径: --ack-file 命中 ⇒ rc=0; 同事件去掉 ack 且 TTL 关闭 ⇒ rc=1。"""
    import types
    repo = tmp_path / "repo"
    (repo / "data" / "logs").mkdir(parents=True)
    stat = {
        "runs": 1, "copied": 176, "skipped": 0, "failed": 0, "exceptions": 0,
        "candidates": 176, "current_failures": [], "undated_failures": [],
        "undated_runs": 0, "log_errors": [], "prior_undated_successes": [],
        "historical_failures": [{"day": "20261129", "run_id": "r-new", "label": "etf-hist",
                                 "source": "etf.log", "line": 1,
                                 "stat": {"failed": 1, "exceptions": 0},
                                 "samples": ["[etf-hist] ⚠ 备份失败样本 "
                                             "etf/589050-all.json [PUT] status=429"]}],
    }
    ack = tmp_path / "ack.json"
    ack.write_text(json.dumps([{"day": "20261129", "run_id": "r-new", "label": "etf-hist",
                                "key": "etf/589050-all.json"}]), encoding="utf-8")
    monkeypatch.setitem(sys.modules, "upload_r2", types.SimpleNamespace(BACKUP_BUCKET="b"))
    monkeypatch.setattr(cpb, "count_landed", lambda ur, day: 176)
    monkeypatch.setattr(cpb, "scan_today_logs", lambda logs_dir, day: dict(stat))
    base = ["check_preupload_backup.py", "--repo", str(repo), "--day", "20261130"]
    monkeypatch.setattr(sys, "argv", base + ["--ack-file", str(ack)])
    with ZeroOutboundTrap() as trap:
        assert cpb.main() == 0 and trap.hits == []
    monkeypatch.setattr(sys, "argv", base + ["--ack-file", str(tmp_path / "none.json"),
                                             "--history-ttl-days", "0"])
    with ZeroOutboundTrap() as trap:
        assert cpb.main() == 1 and trap.hits == []