#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check_sim_trade_fills.py — 仿真交易成交看门狗(2026-12-14, #391; 用户拍板「可以 做吧」)

【为什么需要它(病灶)】
  仿真交易的成交流水写进 `data/sim_trade.db`(sim_trade_fill 表), 但此前没有任何推送通道,
  主会话只能挂 15 分钟一拍的核账巡检定时器轮询 DB 才能发现新成交——每拍都往主会话落文本,
  刷屏且占调度注意力(用户原话「会刷屏…没差异就不用刷给我了」)。本看门狗 = 把「新成交发现」
  从主会话巡检搬进云上 systemd timer, 有新成交走告警链发邮件, 没有就彻底安静零输出。

【模式来源(复用, 不另造)】
  - 告警链 = `scripts/notify.py` CLI(--severe 直发 + --dedup-key/--dedup-window),
    r2_capacity_guard.py 同款(check_data_gap_alerts 同族自管状态 + CLI 兜底);
  - 「无法判定分支必须有稳定 dedup key + 旧格式降级一次告警后自愈」= L60 四条,
    check_fof_backfill.py 的教训沉淀, 本脚本按 L60 逐条落实。

【水位口径(实测核实 2026-12-14, 云上只读 describe)】
  sim_trade_fill.fill_id 是 sha1 哈希串**非单调**, 不能当 max 水位; 用 SQLite `rowid`
  单调递增做水位(云上实测 17 行 max(rowid)=17)。新成交 = `rowid > watermark`。
  sim_trade_fill **没有 etf_code 列**, 必须 `JOIN sim_trade_order o ON f.order_id=o.order_id`
  取 `o.etf_code`(云上实测 join 可用)。side/fill_date/price_kind/price_raw/shares_real
  为 fill 表自有列(云上实测)。

【状态文件】`data/alerts/sim_fill_watch_state.json`:
  {"version": 1, "watermark_rowid": int, "last_fill_id": str|null, "last_check_at": "ISO"}
  - 缺失/旧格式 ⇒ **一次**格式告警(稳定 key `sim_fill_watch_state|missing` /
    `sim_fill_watch_state|bad_format`, 6h 窗, L60: 不许无键轰炸) + 自愈重写;
    重写口径 = 水位取当前 max(rowid)(诚实降级: 旧水位无法确认, 从当前最大行起算,
    重置点之前的成交不再补报, 正文写明这一代价)。
  - 每笔成交**发送成功才推进水位**(原子写 tmp+replace), 部分失败下一轮只重试未发笔。
  - **水位回退守卫(2026-12-14 审查返修 D1)**: DB 从备份恢复/回滚后 max(rowid) 可能
    低于已存水位 ⇒ `rowid > watermark` 恒空 ⇒ 新成交**静默漏报**。每轮正常路径先取
    db_max_rowid 对账, `watermark > db_max` ⇒ 发一条回退告警(稳定键
    `sim_fill_watch_regress|{旧水位}`, 6h 窗)+ 把水位重置为 db_max(**重置无条件先行,
    防吞新成交优先于告警送达**; 回退点之后的新成交从回滚后现状重新拉平通知)。

【告警四元组(docs/ops/alert-checker-registry-20261015.md §2.6 #51)】
  默认 tier: `--severe`(critical 直发邮件; 成交通知走直发是为了替代主会话巡检的即时性)
  dedup 窗口/键: 2592000s(30 天); 键 `sim_fill_notify|{fill_id}`(fill_id 全局唯一,
    30 天窗覆盖重试风暴; 状态文件水位为第一层, CLI dedup 为第二层兜底)
  聚合域: sim_trade(模拟交易)
  首报策略: 必达(发送成功才推进水位, 未真发 rc=4 下轮重试; `notify_sent` 判真发)

【退出码】(供 systemd 与单测判定; unit 不设 SuccessExitStatus, 只有 0 是成功)
  0 = 无新成交(零输出) / 新成交全部通知成功
  2 = sim_trade.db 无法判定(缺库/缺表/查询失败; 稳定键告警一次, L60)
  3 = 守护告警(状态初始化/水位回退)未真发出——对应自愈/重置**均已完成**(状态文件
      已是新水位, 下轮不再重发该守护告警), 非 0 让单元进 systemd failed 状态可见
      (fail-visible; 不承诺下轮重试)
  4 = 成交通知未真发出(水位不推进, 下轮重试)

【硬红线: 只读】对 sim_trade.db 一律只读连接(`file:...?mode=ro`); 本脚本自身只写
  自家状态文件 `data/alerts/sim_fill_watch_state.json`(原子写), 不写任何共享 DB。

【单测】`scripts/tests/test_sim_fill_watch_20261214.py`: 临时 DB(sim_trade_db.SCHEMA)
  + `_notify` 打桩(禁真发邮件, L48) + `--now` 冻结运行时; 全部本地, 不碰生产(L50)。

【用法】
  .venv/bin/python scripts/check_sim_trade_fills.py [--repo PATH] [--db PATH]
      [--state-file PATH] [--dry-run] [--now "YYYY-MM-DDTHH:MM:SS"] [--max-fills N]
  云上 unit: trade-sim-fill-watch.service/.timer(每 15 分钟, 生成源
  docs/deploy/systemd-units-20260912.md §2.48)。

溯源: 2026-12-14 用户拍板 + 任务书 #391(治主会话巡检刷屏)。"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
os.environ.setdefault("NOTIFY_SOURCE", os.path.basename(__file__))
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT_DIR = Path(__file__).absolute().parent
sys.path.insert(0, str(SCRIPT_DIR))
from notify_sent import notify_sent  # noqa: E402  (#241: 真发出判据唯一实现, 不看 rc)
from pick_repo import data_root  # noqa: E402  (#384 批4: 数据根唯一权威入口)

DEFAULT_REPO = data_root()
STATE_VERSION = 1
# L60: 「无法判定/格式坏」类分支的 CLI 兜底去重窗(6h, 与 ops_legacy_events
# UNOBSERVABLE_DEDUP_WINDOW 同值); 真正的防轰炸靠自愈重写(下轮起状态合法)。
FORMAT_ALERT_DEDUP_WINDOW = 6 * 3600
# 成交通知键的兜底窗(30 天): fill_id 全局唯一, 窗内同键 suppress 只会挡住
# 「水位推进失败后的重试风暴」, 永远不会误挡不同成交。
FILL_DEDUP_WINDOW = 30 * 24 * 3600
# 单轮处理上限(L55 最坏路径复算: N×通知 90s + 查询 30s; 默认 10 笔 ⇒ 内层最坏
# 930s, 外层 TimeoutStartSec=1200 留梯度。超出部分下一轮接着发, 水位只推进到最后
# 一笔发送成功处)。
DEFAULT_MAX_FILLS = 10
NOTIFY_TIMEOUT_S = 90        # 单次 notify 子进程超时(check_data_gap_alerts/r2 同族)
QUERY_TIMEOUT_S = 30         # sqlite 查询超时(只读小表, 30s 足够)


def _now_iso(now: dt.datetime | None = None) -> str:
    return (now or dt.datetime.now()).strftime("%Y-%m-%dT%H:%M:%S")


def read_state(path: Path) -> tuple[dict | None, str | None]:
    """读水位状态。返回 (state, problem); problem = 'missing' | 'bad_format:<原因>'。

    L60②: 解析失败时把「缺什么/坏在哪」带回去进告警正文, 不静默; 不在这里发告警
    (发告警+自愈在 caller 一处收口, 保证「一次告警+重写」原子配套)。
    """
    if not path.exists():
        return None, "missing"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"bad_format:读取/解析失败 {type(exc).__name__}: {exc}"
    if not isinstance(raw, dict) or not isinstance(raw.get("watermark_rowid"), int) \
            or raw["watermark_rowid"] < 0:
        want = '{"version": 1, "watermark_rowid": <int>, "last_fill_id": <str|null>, "last_check_at": <ISO>}'
        got = ("缺 watermark_rowid 或其非非负整数" if isinstance(raw, dict)
               else f"顶层是 {type(raw).__name__} 非 JSON 对象")
        return None, f"bad_format:{got}; 期望格式 {want}"
    return raw, None


def write_state(path: Path, state: dict) -> None:
    """原子写状态(tmp + os.replace, 与数据产物原子写同口径)。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def db_max_rowid(db_path: Path) -> int:
    """只读连接取 max(rowid); 库/表不存在 → raise(L60: 无法判定不装健康)。"""
    if not db_path.exists():
        raise FileNotFoundError(f"sim_trade.db 不存在: {db_path}")
    uri = f"file:{db_path}?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=QUERY_TIMEOUT_S)
    try:
        row = con.execute("SELECT MAX(rowid) FROM sim_trade_fill").fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    finally:
        con.close()


def fetch_new_fills(db_path: Path, watermark: int, limit: int) -> list[dict]:
    """水位之后的新成交(rowid 升序, 至多 limit 笔), join order 取 etf_code。只读。"""
    if not db_path.exists():
        raise FileNotFoundError(f"sim_trade.db 不存在: {db_path}")
    uri = f"file:{db_path}?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=QUERY_TIMEOUT_S)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT f.rowid AS rid, f.fill_id, f.side, f.fill_date, f.fill_time,"
            " f.price_kind, f.price_raw, f.shares_real, f.price_source, f.status,"
            " o.etf_code"
            " FROM sim_trade_fill f JOIN sim_trade_order o ON f.order_id = o.order_id"
            " WHERE f.rowid > ? ORDER BY f.rowid ASC LIMIT ?",
            (watermark, limit)).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def _side_cn(side) -> str:
    """side 中文(2026-12-14 审查返修: 非常规值不冒充「卖出」, 显式标未知)。"""
    return {"buy": "买入", "sell": "卖出"}.get(side, f"未知(side={side})")


def fill_subject(fill: dict) -> str:
    return f"仿真交易{_side_cn(fill['side'])}成交 {fill['etf_code']} @{fill['price_raw']}"


def fill_body(fill: dict, now_iso: str) -> str:
    side = _side_cn(fill["side"])
    lines = [
        f"仿真交易{side}成交(由云上看门狗 trade-sim-fill-watch 发现, 替代主会话巡检):",
        f"- 标的: {fill['etf_code']}",
        f"- 方向: {fill['side']}({side})",
        f"- 成交价: {fill['price_raw']}",
        f"- 份额: {fill['shares_real']}",
        f"- 成交日: {fill['fill_date']}" + (f" {fill['fill_time']}" if fill.get("fill_time") else ""),
        f"- 价格口径: {fill['price_kind']}(来源 {fill.get('price_source') or '未知'})",
        f"- 状态: {fill.get('status') or '未知'}; fill_id: {fill['fill_id']}",
        f"- 发现时点: {now_iso}",
    ]
    return "\n".join(lines)


def _notify(repo: Path, subject: str, body: str, dedup_key: str, dedup_window: int) -> bool:
    """经 scripts/notify.py CLI 发送(--severe 直发邮件+镜像 latest.md; critical
    episode 登记只认白名单键, sim_fill_* 键不在其中, 不会产生 open 事件残留)。
    返回 = 是否真发出(notify_sent 判据, rc 不参与)。

    单测打桩点: 测试替换本函数(禁真发邮件, L48), 不跑真子进程。
    """
    cmd = [sys.executable, str(repo / "scripts" / "notify.py"), subject, body,
           "--severe", "--from-prefix", "[成交]",
           "--dedup-key", dedup_key, "--dedup-window", str(dedup_window)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=NOTIFY_TIMEOUT_S, check=False,
                              env={**os.environ, "REPO": str(Path(repo).absolute())})
    except subprocess.TimeoutExpired:
        print("[sim_fill_watch] notify 子进程超时", file=sys.stderr)
        return False
    out = (proc.stdout or "") + (proc.stderr or "")
    if not notify_sent(out):
        print(f"[sim_fill_watch] notify 未真发出(rc={proc.returncode}): {out.strip()[-300:]}",
              file=sys.stderr)
        return False
    return True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="仿真交易成交看门狗(有新成交才发声, 没有零输出)")
    ap.add_argument("--repo", default=str(DEFAULT_REPO), help="数据仓根(trade-data)")
    ap.add_argument("--db", default=None,
                    help="sim_trade.db 路径(默认 <repo>/data/sim_trade.db; 单测传临时库)")
    ap.add_argument("--state-file", default=None,
                    help="水位状态文件(默认 <repo>/data/alerts/sim_fill_watch_state.json)")
    ap.add_argument("--now", default=None, help="冻结运行时 ISO(单测用; 默认真实现在)")
    ap.add_argument("--max-fills", type=int, default=DEFAULT_MAX_FILLS,
                    help=f"单轮最多通知笔数(默认 {DEFAULT_MAX_FILLS}, 超出下轮接着发)")
    ap.add_argument("--dry-run", action="store_true",
                    help="不真发通知(打印代替), 不写默认状态文件; 显式 --state-file 视为自测意图照常写")
    args = ap.parse_args(argv)

    repo = Path(args.repo)
    db_path = Path(args.db) if args.db else repo / "data" / "sim_trade.db"
    state_path = Path(args.state_file) if args.state_file else repo / "data" / "alerts" / "sim_fill_watch_state.json"
    now = dt.datetime.strptime(args.now, "%Y-%m-%dT%H:%M:%S") if args.now else dt.datetime.now()
    now_iso = _now_iso(now)

    # ① 状态文件: 缺失/旧格式 → 一次格式告警(L60: 稳定 key + 写明缺什么) + 自愈重写。
    #    写状态契约(r2_capacity_guard 同款): dry-run 不写默认状态文件(零副作用);
    #    显式 --state-file = 自测意图, dry-run 也照常写(用于验证自愈/水位逻辑)。
    explicit_state = bool(args.state_file)
    state, problem = read_state(state_path)
    if problem:
        detail = ("状态文件不存在(首次部署/被清), " if problem == "missing"
                  else f"状态文件旧格式/损坏({problem}), ") \
                 + "水位无法确认 ⇒ 重置为当前 max(rowid) 起算, 重置点之前的成交不再补报。"
        key = "sim_fill_watch_state|" + ("missing" if problem == "missing" else "bad_format")
        try:
            baseline = db_max_rowid(db_path)
        except Exception as exc:  # noqa: BLE001  库同时不可读 = 无法判定(L60)
            print(f"SIM_FILL_WATCH_ERROR 无法判定: {type(exc).__name__}: {exc}", file=sys.stderr)
            if not args.dry_run:
                _notify(repo, "仿真交易成交看门狗无法判定",
                        f"sim_trade.db 无法读取: {type(exc).__name__}: {exc}\n"
                        f"- db: {db_path}\n- 时点: {now_iso}",
                        "sim_fill_watch_db|unobservable", FORMAT_ALERT_DEDUP_WINDOW)
            return 2
        if not args.dry_run:
            sent = _notify(repo, "仿真交易成交看门狗状态初始化",
                           detail + f"\n- 状态文件: {state_path}\n- 水位自愈时点: {now_iso}"
                           + f"\n- 重置后水位(rowid): {baseline}",
                           key, FORMAT_ALERT_DEDUP_WINDOW)
        else:
            sent = False
            print(f"[sim_fill_watch] dry-run: 状态初始化告警 (key={key}, baseline={baseline})")
        if args.dry_run and not explicit_state:
            # dry-run + 默认状态文件: 不重写(零副作用), 等真跑时自愈。
            state = {"version": STATE_VERSION, "watermark_rowid": baseline,
                     "last_fill_id": None, "last_check_at": now_iso}
        else:
            write_state(state_path, {"version": STATE_VERSION, "watermark_rowid": baseline,
                                      "last_fill_id": None, "last_check_at": now_iso})
            state = {"version": STATE_VERSION, "watermark_rowid": baseline,
                     "last_fill_id": None, "last_check_at": now_iso}
            if not sent and not args.dry_run:
                # 自愈已完成(状态已重写, 下轮不再触发格式告警/不再重发该键);
                # rc=3 让单元进 systemd failed 状态可见(fail-visible, 不承诺下轮重试)。
                return 3

    # ② 取 db max(rowid)(回退对账用)→ 查水位之后的新成交(只读)。缺表/库/查询失败
    #    = 无法判定, 不装健康(rc2, 稳定键告警一次, L60)。
    def _unobservable(exc: Exception) -> int:
        print(f"SIM_FILL_WATCH_ERROR 无法判定: {type(exc).__name__}: {exc}", file=sys.stderr)
        if not args.dry_run:
            _notify(repo, "仿真交易成交看门狗无法判定",
                    f"sim_trade.db 读取失败: {type(exc).__name__}: {exc}\n"
                    f"- db: {db_path}\n- 期望表: sim_trade_fill(自有列 side/fill_date/price_kind/"
                    f"price_raw/shares_real, etf_code 需 join sim_trade_order)\n- 时点: {now_iso}",
                    "sim_fill_watch_db|unobservable", FORMAT_ALERT_DEDUP_WINDOW)
        return 2

    try:
        db_max = db_max_rowid(db_path)
    except Exception as exc:  # noqa: BLE001
        return _unobservable(exc)

    # ②b 水位回退守卫(2026-12-14 审查返修 D1): DB 从备份恢复/回滚后 max(rowid)
    #     可能低于已存水位 ⇒ fetch 恒空 ⇒ 新成交静默漏报。对账发现回退 ⇒ 发一条
    #     回退告警(稳定键含旧水位, 6h 窗)+ 水位重置为 db_max。重置**无条件先行**
    #     (不吞新成交优先于告警送达); 告警未真发出 ⇒ rc3 fail-visible(水位已重置,
    #     下轮不再补发回退告警, 由 systemd failed 状态通道兜底可见)。
    if state["watermark_rowid"] > db_max:
        old_wm = state["watermark_rowid"]
        regress_key = f"sim_fill_watch_regress|{old_wm}"
        state = {"version": STATE_VERSION, "watermark_rowid": db_max,
                 "last_fill_id": None, "last_check_at": now_iso}
        if args.dry_run and not explicit_state:
            print(f"[sim_fill_watch] dry-run: 水位回退告警 (key={regress_key}, "
                  f"{old_wm} -> {db_max}); 默认状态文件不重写(零副作用)")
        else:
            write_state(state_path, state)  # 重置先于告警送达
            if args.dry_run:
                print(f"[sim_fill_watch] dry-run: 水位回退告警 (key={regress_key}, "
                      f"{old_wm} -> {db_max})")
            elif not _notify(repo, "仿真交易成交看门狗水位回退",
                             f"水位回退: 状态文件水位(rowid={old_wm}) 高于 DB 当前"
                             f"max(rowid)={db_max}, 疑似 DB 从备份恢复/回滚。"
                             f"已把水位重置为 {db_max}, 回退点之后的新成交将从回滚后"
                             f"现状重新拉平通知(重置点之前的差额行不再补报)。\n"
                             f"- db: {db_path}\n- 状态文件: {state_path}"
                             f"\n- 重置时点: {now_iso}",
                             regress_key, FORMAT_ALERT_DEDUP_WINDOW):
                return 3

    try:
        fills = fetch_new_fills(db_path, state["watermark_rowid"], args.max_fills)
    except Exception as exc:  # noqa: BLE001
        return _unobservable(exc)

    # ③ 核心目的: 无新成交 → exit 0 零输出零告警。
    if not fills:
        return 0

    # ④ 有新成交: 每笔一封(键含 fill_id), 发送成功才推进水位(原子写)。
    if args.dry_run:
        for fill in fills:
            print(f"[sim_fill_watch] dry-run 将通知: {fill_subject(fill)} "
                  f"(key=sim_fill_notify|{fill['fill_id']})")
        return 0
    failed = False
    for fill in fills:
        key = f"sim_fill_notify|{fill['fill_id']}"
        ok = _notify(repo, fill_subject(fill), fill_body(fill, now_iso),
                     key, FILL_DEDUP_WINDOW)
        if not ok:
            failed = True
            break  # 水位停在最后成功笔, 下轮从断点重试(CLI dedup 兜底防重发)
        write_state(state_path, {"version": STATE_VERSION, "watermark_rowid": fill["rid"],
                                 "last_fill_id": fill["fill_id"], "last_check_at": now_iso})
    if failed:
        return 4
    return 0


if __name__ == "__main__":
    sys.exit(main())
