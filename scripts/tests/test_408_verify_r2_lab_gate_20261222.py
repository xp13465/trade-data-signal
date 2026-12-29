# -*- coding: utf-8 -*-
"""#408(2026-12-22): verify-r2 lab 通道「update_lab 正主时窗」门控。

背景(12-21 RCA, docs/ops/overfit-fail-rca-20261221.md §二): r2_upload_async 平日增量
verify 与 update_lab.sh 19:00 重算竞态 —— verify 比对时本地已被 update_lab 重写而 R2
仍旧版; lab 族(lab / trade-sim-json 通道 + all-data 的 trade_sim_indices.json)不在 #397
独立链登记表 ⇒ 全量计数, 12-07/12-14/12-21 三连周一实发 verify_r2_mass_mismatch 周频
误报(12-21 实发 158>50; 补传后 R2==本地逐位一致 = 纯时窗噪声)。门控只消灭该时窗噪声:
  · update_lab 当日未完成/正在跑(今日日志无收尾行) ⇒ lab 族 mismatch 仅补传不计数
    (自动补传/漂移防护自愈机制不变), mass_mismatch 告警不触发;
  · 当日已完成(今日日志含收尾行, 含「非交易日」「超时放弃」变体) ⇒ 照常计数照报
    (真故障判别维度零收窄, memory: alert-denoise-keep-fault-discriminator);
  · 判定源缺失/损坏 ⇒ fail-open(True) = 按已完成处理, 告警照发。

被测面(scripts/upload_r2.py):
  A. `_lab_regen_done_today()`: 状态机 —— 今日日志含收尾行→True / 无收尾行(正在跑)→
     False / 无今日日志(未启动)→False / 当日多本取最新(force 补跑+timer) /
     「非交易日」「超时放弃」收尾变体→True / 日志目录缺失→True(fail-open) /
     最新日志不可读→True(fail-open, stderr 留行)。
  B. cmd_verify_r2 lab 通道: 正在跑 ⇒ 60 个 mismatch 仅补传不计数(0 告警 + #408
     透明段可反查), 补传全量照发(自愈机制不收窄)。
  C. 当日已完成 ⇒ 照计照报(mass_mismatch 告警发出)。
  D. trade-sim-json 整通道同门控。
  E. all-data 只压 trade_sim_indices.json(per-file 范围): 51 个非 lab 文件照计
     (告警发, 计数=51) + trade_sim_indices.json 被 #408 压掉 + lab_ablation.json 仍归
     #397 per-key 压掉(双层门控不叠加、不重复扣、不互相削弱)。
  F. 门控不外溢: fund-nav 通道行为与 #394 完全一致(正主已跑照报/未跑静默), 与 lab
     门控正交。
  G. 判别力负控: 门控被删(stub 恒已完成) ⇒ 正在跑场景必告警(红), 保 B 用例非空断言。

时敏处理(§18 L51 / memory tests-freeze-today-must-inject):
  · 门控取 time.strftime 真实时钟拼日志名前缀 ⇒ 测试不写死日期字面量, 今日/昨日动态
    生成(隔天平移跑仍绿);
  · cmd_verify_r2 的周日全量分支冻结 2026-12-17(周四, 平日增量);
  · #397 门控 _now() 用 R2_NOW_OVERRIDE 注入场景时刻(生产单点冻结通道)。

零网络/零 R2 写/零真实通知: s3_head/_upload_glob/_assert_no_double_upload/
_load_standalone_ledger 全 monkeypatch; notify 以 fake 模块注入 sys.modules(打桩铁律
memory: notify-script-selftest-must-stub); http.client.connect 阻断兜底。
跑法: .venv/bin/python -m pytest -q scripts/tests/test_408_verify_r2_lab_gate_20261222.py
"""
import datetime as _dt
import http.client
import json
import os
import sys
import time
import types
from pathlib import Path

import pytest

import upload_r2 as ur  # noqa: E402

N_LAB = 60            # lab / trade-sim-json 通道 mismatch 数(> 阈值 50: 计数保留时必告警)
N_OTHER = 51          # all-data 非 lab 文件数(> 阈值 50: 未被门控 ⇒ 必告警)
NOW_OVERRIDE = "2026-12-22T10:00:00"          # #397 门控 _now() 冻结(与台账 ts 相对判定)
LEDGER_TS_YESTERDAY = "2026-12-21 10:00:00"   # 昨日(<72h): #397 per-key 门控应压掉


# ---------------- 冻结与隔离基建(写法照抄 test_394 / test_397 先例) ----------------
class _FakeDate(_dt.date):
    """冻结 upload_r2 的「今天」= 2026-12-17 周四(平日增量分支, 不依赖真实星期)。"""

    @classmethod
    def today(cls):
        return cls(2026, 12, 17)


class _FakeDT:
    date = _FakeDate
    datetime = _dt.datetime
    timedelta = _dt.timedelta
    timezone = _dt.timezone


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    monkeypatch.delenv("R2_NOW_OVERRIDE", raising=False)  # 防外部泄漏进本文件用例

    def _boom(*_a, **_k):
        raise AssertionError("自测期禁止真实网络连接(零外发铁律)")

    for cls in (http.client.HTTPConnection, http.client.HTTPSConnection):
        monkeypatch.setattr(cls, "connect", _boom, raising=False)


def _mk_notify_fake(monkeypatch):
    """打桩 notify: 只记录调用, 零真实外发; send 返回 email 成功(让 update_dedup 被调)。"""
    calls = []

    def _send(subject, body, from_prefix=None, ledger_key=None, **kw):
        calls.append({"subject": subject, "body": body, "ledger_key": ledger_key})
        return {"email": True}

    fake = types.ModuleType("notify")
    fake.check_dedup = lambda *a, **k: False
    fake.send = _send
    fake.update_dedup = lambda *a, **k: None
    monkeypatch.setitem(sys.modules, "notify", fake)
    return calls


def _today() -> str:
    return time.strftime("%Y%m%d")


def _yesterday() -> str:
    return (_dt.datetime.now() - _dt.timedelta(days=1)).strftime("%Y%m%d")


def _lab_log_name(date_str: str, hhmm: str = "1900") -> Path:
    return Path(f"update_lab_{date_str}_{hhmm}.log")


def _mk_tree(tmp_path, monkeypatch, *, channels=("lab",), log_mode="running",
             n_files=N_LAB, ledger=None, hhmm_list=None):
    """构造 verify 临时树 + update_lab 日志场景。

    channels: "lab"→data/lab/*.json; "trade-sim-json"→data/trade_sim/*.json;
              "fund-nav"→data/nav_bucket/*.json(状态文件另由 fundnav_state 控制);
              "all-data"→data/ 顶层 51 个 other_*.json + trade_sim_indices.json +
              lab_ablation.json。
    log_mode: running/done/skip/giveup/none(只写昨日日志)/nodir(不建 logs)/
              unreadable(今日日志路径是目录)。
    hhmm_list: 当日多本日志的 stamp 列表(与 log_mode 联动, 全部同 mode)。
    """
    static = tmp_path / "static-site"
    data = static / "data"
    data.mkdir(parents=True)
    for ch in channels:
        d = data / {"lab": "lab", "trade-sim-json": "trade_sim", "fund-nav": "nav_bucket"}.get(ch, ".")
        if ch == "all-data":
            for i in range(N_OTHER):
                (data / f"other_{i:02d}.json").write_bytes(b'{"i":' + str(i).encode() + b',"pad":"' + b"N" * 300 + b'"}')
            (data / "trade_sim_indices.json").write_bytes(b'{"idx":[1,2,3],"pad":"' + b"N" * 200 + b'"}')
            (data / "lab_ablation.json").write_bytes(b'{"ablation":true,"pad":"' + b"N" * 200 + b'"}')
        else:
            d.mkdir(parents=True, exist_ok=True)
            for i in range(n_files):
                (d / f"lab_backtest_{i:03d}.json").write_bytes(
                    b'{"i":' + str(i).encode() + b',"pad":"' + b"N" * 400 + b'"}')
    monkeypatch.setattr(ur, "STATIC_DIR", static)
    monkeypatch.setattr(ur, "ROOT", tmp_path)  # 同 test_394: 钉死 ROOT 防回退主仓真实目录
    # 通道护栏(同 test_394): 任何存在的通道目录必须落在临时树内
    real_root = os.path.realpath(str(tmp_path))
    for ch in ur._R2_CHANNELS:
        d = ch["local_dir"]()
        if not d.exists():
            continue
        rp = os.path.realpath(str(d))
        assert os.path.commonpath([real_root, rp]) == real_root, \
            f"通道 {ch['label']} 解析到临时树之外: {d}"
    # update_lab 日志场景
    log_dir = tmp_path / "data" / "logs"
    if log_mode != "nodir":
        log_dir.mkdir(parents=True, exist_ok=True)
        if log_mode != "none":
            _write_lab_log_raw(log_dir, _today(), log_mode, hhmm_list)
        # 昨日日志常驻(证明「无今日日志」与「今日在跑」可区分)
        _write_lab_log_raw(log_dir, _yesterday(), "done", None)
    return static


def _write_lab_log_raw(log_dir, date_str, mode, hhmm_list):
    log_dir.mkdir(parents=True, exist_ok=True)
    hhmm_list = hhmm_list or ["1900"]
    for hhmm in hhmm_list:
        p = log_dir / _lab_log_name(date_str, hhmm)
        if mode == "unreadable":
            p.mkdir(parents=True, exist_ok=True)  # 目录形态: open() 必炸 → fail-open
            continue
        lines = [f"=== update_lab.sh 开始 {date_str} {hhmm[:2]}:{hhmm[2:]}:00 ===",
                 "-> [1/12] lab_simulate 单信号..."]
        if mode == "done":
            lines.append(f"=== update_lab.sh 结束 {date_str} 19:15:24 耗时 924s（15min）===")
        elif mode == "skip":
            lines.append(f"=== update_lab.sh 结束（非交易日）{date_str} 19:00:00 ===")
        elif mode == "giveup":
            lines.append(f"=== update_lab.sh 结束（超时放弃）{date_str} 20:30:00 退出码=1 ===")
        # mode == "running": 无收尾行
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _run_verify(monkeypatch, capsys, ledger=None, gate_stub=None):
    """跑 cmd_verify_r2(冻结周四/已打桩引擎/已打桩 notify), 返回 (告警调用, 补传清单, out, err)。"""
    import r2_safe_write

    monkeypatch.setattr(ur, "datetime", _FakeDT)
    monkeypatch.setenv("R2_NOW_OVERRIDE", NOW_OVERRIDE)
    calls = _mk_notify_fake(monkeypatch)

    # #462 修②: 补传后复验会再走一轮 _check —— 受保护键(nav_bucket)走 SafeWriter.get
    # 旧读, 补传桩把内容写进 repaired(旧读可见)模拟「补传真实生效」, 复验归零(不模拟生效
    # 会触发新增残留告警, 混淆本文件对 lab 门控的既有断言口径)。
    repaired = {}

    class _FakeSafe:
        def __init__(self, *_a, **_k):
            pass

        def get(self, key):
            _b = repaired.get(key)
            return (_b,) if _b is not None else None

    monkeypatch.setattr(r2_safe_write, "SafeWriter", _FakeSafe)
    sent = []
    store = {}   # 空 store: 全部 key 404 → 全部 mismatch(「R2 无此 key」形态)

    def _fake_head(key, bucket=None, keep_alive=False, with_len=False, timeout=None, attempts=5):
        entry = store.get(key)
        if entry is None:
            return (404, None, 0) if with_len else (404, None)
        return (200, f'"{__import__("hashlib").md5(entry).hexdigest()}"')

    def _fake_upload(local_dir, patterns, prefix, only_files=None, on_success=None,
                     verify_etag=False, gzip_compress=False):
        files = sorted(Path(f) for f in (only_files or []))
        # #462 修②: 补传桩同时写 store(模拟补传真实生效), 让补传后复验归零 —— 不模拟生效
        # 会触发新增的残留告警路径, 混淆本文件对 lab 门控的既有断言口径。
        # lab 通道 gzip=True: verify 按压缩后 md5 对账, 故存 _gzip_bytes(内容)。
        for f in files:
            content = f.read_bytes()
            _stored = ur._gzip_bytes(content) if gzip_compress else content
            store[f"{prefix}/{f.name}"] = _stored
            repaired[f"{prefix}/{f.name}"] = _stored   # 受保护键旧读可见(压缩字节, 与旧读契约一致)
        sent.extend(f.name for f in files)
        return len(files), len(files), [], [f"{prefix}/{f.name}" for f in files]

    monkeypatch.setattr(ur, "s3_head", _fake_head)
    monkeypatch.setattr(ur, "_upload_glob", _fake_upload)
    monkeypatch.setattr(ur, "_assert_no_double_upload", lambda d: True)
    monkeypatch.setattr(ur, "_load_standalone_ledger",
                        lambda warn=True: (dict(ledger or {}), "ok", False))
    if gate_stub is not None:
        monkeypatch.setattr(ur, "_lab_regen_done_today", gate_stub)
    ur.cmd_verify_r2()
    captured = capsys.readouterr()
    return calls, sent, captured.out, captured.err


# ---------------- A: 判定函数状态机 ----------------
def test_regen_done_states(tmp_path, monkeypatch, capsys):
    static = tmp_path / "static-site"
    (static / "data").mkdir(parents=True)
    monkeypatch.setattr(ur, "STATIC_DIR", static)
    monkeypatch.setattr(ur, "ROOT", tmp_path)
    log_dir = tmp_path / "data" / "logs"

    _write_lab_log_raw(log_dir, _today(), "done", None)
    assert ur._lab_regen_done_today() is True, "今日日志含收尾行 → 已完成"

    # 同名文件重写为 running(覆盖上一本 done) → 正在跑
    _write_lab_log_raw(log_dir, _today(), "running", None)
    assert ur._lab_regen_done_today() is False, "今日日志无收尾行 → 正在跑"

    # 无今日日志(只留昨日 done 日志) → False
    for p in log_dir.glob(_lab_log_name(_today()).name.replace("1900", "*")):
        p.unlink()
    _write_lab_log_raw(log_dir, _yesterday(), "done", None)
    assert ur._lab_regen_done_today() is False, "无今日日志 → 当日未启动"

    # 当日多本: 最新一本在跑、早跑已完成 → False(force 补跑后 timer 再跑, 以最新为准)
    _write_lab_log_raw(log_dir, _today(), "done", ["1200"])
    _write_lab_log_raw(log_dir, _today(), "running", ["1900"])
    assert ur._lab_regen_done_today() is False, "最新日志在跑 → 未完成(不看更早的已完成)"
    # 当日多本: 早跑在跑、最新已完成 → True
    _write_lab_log_raw(log_dir, _today(), "running", ["1200"])
    _write_lab_log_raw(log_dir, _today(), "done", ["1900"])
    assert ur._lab_regen_done_today() is True, "最新日志已完成 → 已完成"

    # 收尾行变体: 非交易日 / 超时放弃(均代表本轮收尾, 本地不再变动)
    _write_lab_log_raw(log_dir, _today(), "skip", ["2000"])
    assert ur._lab_regen_done_today() is True, "「结束（非交易日）」也算已收尾"
    _write_lab_log_raw(log_dir, _today(), "giveup", ["2100"])
    assert ur._lab_regen_done_today() is True, "「结束（超时放弃）」也算已收尾"

    # fail-open: 最新日志不可读(目录形态)
    for p in log_dir.glob(_lab_log_name(_today()).name.replace("1900", "*")):
        if p.is_dir():
            import shutil
            shutil.rmtree(p)
        else:
            p.unlink()
    _write_lab_log_raw(log_dir, _today(), "unreadable", ["2200"])
    capsys.readouterr()
    assert ur._lab_regen_done_today() is True, "最新日志不可读 → fail-open True"
    assert "fail-open" in capsys.readouterr().err, "判定失败必须留 stderr 一行可反查"


def test_regen_done_failopen_dir_missing(tmp_path, monkeypatch, capsys):
    static = tmp_path / "static-site"
    (static / "data").mkdir(parents=True)
    monkeypatch.setattr(ur, "STATIC_DIR", static)
    monkeypatch.setattr(ur, "ROOT", tmp_path)
    capsys.readouterr()
    assert ur._lab_regen_done_today() is True, "日志目录缺失 → fail-open True(照计)"
    assert "fail-open" in capsys.readouterr().err


# ---------------- B: 正在跑 = 静默补传不告警(lab 通道) ----------------
def test_gate_silent_when_update_lab_running(tmp_path, monkeypatch, capsys):
    _mk_tree(tmp_path, monkeypatch, channels=("lab",), log_mode="running")
    calls, sent, out, err = _run_verify(monkeypatch, capsys)
    # ① 全量自动补传(漂移防护/自愈机制不变)
    assert len(sent) == N_LAB, f"时窗错位也必须全量补传, 实际 {len(sent)}"
    # ② mass_mismatch 告警零触发
    assert calls == [], f"update_lab 正在跑时不得发 mass_mismatch 告警, 实际发了: {calls}"
    assert "阈值 50" not in (out + err)
    # ③ 门控透明段可反查(含 #408 标记与原因)
    assert "lab 正主时窗错位" in out
    assert "(#408)" in out


# ---------------- C: 当日已完成 = 照计照报 ----------------
def test_gate_alerts_when_update_lab_done(tmp_path, monkeypatch, capsys):
    _mk_tree(tmp_path, monkeypatch, channels=("lab",), log_mode="done")
    calls, sent, out, err = _run_verify(monkeypatch, capsys)
    assert len(sent) == N_LAB, "已完成场景同样必须全量补传"
    assert len(calls) == 1, f"已完成仍脱节必须发 1 条告警, 实际 {len(calls)}"
    assert "疑似上传未生效" in calls[0]["subject"]   # #462 修④: 标题已换中性描述
    assert calls[0]["ledger_key"] == "verify_r2_mass_mismatch"
    assert "lab 正主时窗错位" not in out, "已完成时门控静默行不得出现"


# ---------------- D: trade-sim-json 整通道同门控 ----------------
def test_gate_covers_tradesim_json_channel(tmp_path, monkeypatch, capsys):
    _mk_tree(tmp_path, monkeypatch, channels=("trade-sim-json",), log_mode="running")
    calls, sent, out, err = _run_verify(monkeypatch, capsys)
    assert len(sent) == N_LAB, "trade-sim-json 时窗错位也必须全量补传"
    assert calls == [], "trade-sim-json 通道在 update_lab 正在跑时同样不得告警"
    assert "lab 正主时窗错位" in out


# ---------------- E: all-data 只压 trade_sim_indices.json(per-file) ----------------
def test_gate_all_data_per_file_scope(tmp_path, monkeypatch, capsys):
    _mk_tree(tmp_path, monkeypatch, channels=("all-data",), log_mode="running",
             ledger={"data/lab_ablation.json": LEDGER_TS_YESTERDAY})
    calls, sent, out, err = _run_verify(monkeypatch, capsys, ledger={"data/lab_ablation.json": LEDGER_TS_YESTERDAY})
    n_total = N_OTHER + 2  # 51 other + trade_sim_indices + lab_ablation
    # ① 全量补传(53 个: 含被 #407/#397/#408 压掉的对象)
    assert len(sent) == n_total, f"all-data 时窗错位也必须全量补传, 实际 {len(sent)}"
    # ② 非 lab 文件照计(51 > 50 ⇒ 告警必发), 计数恰好 51(两个门控对象都不计入)
    assert len(calls) == 1, "51 个非 lab 文件照计 ⇒ 必须发告警"
    assert "本轮待核查 51 个 key" in calls[0]["body"], \
        f"计数必须恰为 51(#408/#397 各压 1 不多扣), body: {calls[0]['body'][:300]}"
    # ③ #408 透明段只点名 trade_sim_indices.json
    assert "trade_sim_indices.json" in out
    assert "lab 正主时窗错位" in out
    # ④ #397 对 lab_ablation.json 的 per-key 门控原样保留(不被 #408 覆盖/削弱)
    assert "独立链时窗错位" in out
    assert "lab_ablation.json" in out


# ---------------- F: 门控不外溢(fund-nav 行为与 #394 一致) ----------------
def _mk_fundnav_state(tmp_path, updated_at):
    sd = tmp_path / "data"
    sd.mkdir(parents=True, exist_ok=True)
    (sd / ".r2_fund_nav_state.json").write_text(json.dumps(
        {"version": 1, "updated_at": updated_at, "mode": "增量",
         "count": 51, "changed": []}), encoding="utf-8")


def test_gate_not_touch_fundnav(tmp_path, monkeypatch, capsys):
    _mk_tree(tmp_path, monkeypatch, channels=("fund-nav",), log_mode="running")
    today = time.strftime("%Y-%m-%d")
    yesterday = (_dt.datetime.now() - _dt.timedelta(days=1)).strftime("%Y-%m-%d")
    # ① fund-nav 正主已跑(updated_at=今日) + update_lab 正在跑 ⇒ fund-nav 照计照报
    _mk_fundnav_state(tmp_path, today)
    calls, sent, out, err = _run_verify(monkeypatch, capsys)
    assert len(calls) == 1, "fund-nav 正主已跑 ⇒ 51 个 mismatch 必须照计告警(lab 门控不得外溢)"
    assert len(sent) == N_LAB
    # ② fund-nav 正主未跑(updated_at=昨日) ⇒ #394 门控照旧静默(不因 #408 改变)
    _mk_fundnav_state(tmp_path, yesterday)
    calls2, sent2, out2, err2 = _run_verify(monkeypatch, capsys)
    assert calls2 == [], "fund-nav 正主未跑 ⇒ #394 门控照旧只补传不计数"
    assert len(sent2) == N_LAB
    assert "正主上传链当日未跑" in out2


# ---------------- G: 判别力负控(门控被删 ⇒ 正在跑用例必红) ----------------
def test_discriminating_power_gate_removed(tmp_path, monkeypatch, capsys):
    """把门控函数 stub 成「恒已完成」(等价于门控被删) ⇒ 正在跑场景必须出现告警。

    这保证 B 用例真的在测门控, 而不是靠「告警链本来就不发」的空断言假绿。
    """
    _mk_tree(tmp_path, monkeypatch, channels=("lab",), log_mode="running")
    calls, _sent, _out, _err = _run_verify(
        monkeypatch, capsys, gate_stub=lambda: True)
    assert len(calls) == 1, "门控失效时正在跑场景也告警 ⇒ B 用例判别力成立"
