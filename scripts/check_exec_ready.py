#!/usr/bin/env python3
"""check_exec_ready.py — 自动交易「接真客户端上线」readiness 自检(G20,批 4b)。

【用途】未来把模拟执行切到真实券商前,一次性核对 7 项是否就绪;缺任一(real 模式)
  按 exit 2 列出缺项, 不真跑 real。

【红线(本批)】
  · **默认 mock 只读**:默认 ``--mode mock`` 只核对代码侧就绪(合规/对账/留存/熔断),
    不要求报备/账户/URL, 也不触网。
  · **绝不构造 EasyTraderClient**:本脚本只读环境变量与代码文件,不 import 客户端、
    不连接、不 prepare、不 health 探测;「客户端健康」只核配置项是否齐全(配置层)。
  · **零写入**:不写 DB / 不写审计 / 不写状态文件;只读文件与环境变量。

7 项(real 模式 7 项全为必过;mock 模式下 1-3 记 info, 4-7 必过):
  1. filing          报备号 + 策略ID 已填(非占位);token 不在本脚本核验范围(不落文件)。
  2. account         账户号 + 每日金额/委托上限(min_balance/daily_amount_cap/
                     max_orders_per_day)配置合法。
  3. client_health   券商 URL + Token 配置齐全(仅配置层,不连接)。
  4. rate_limit      合规模块可加载;限速参数在硬上限内(<=15/秒,>=15 需 allow_hf)。
  5. log_retention   月度归档 + 留存巡检已纳入 exec_audit_*.jsonl + exec_broker_io_*.jsonl,
                     并实测月度券商 IO 文件名(YYYYMM)能被收集解析(防空转覆盖)。
  6. reconcile       对账脚本存在, 公开导出已过滤 stage='reconcile';
                     并真实调用一次 reconcile dry-run(临时空账本烟测)确认 blocking=0、零写入。
                     真实账户数据的 blocking=0 必须在切换演练当日用 live 账本另跑(见 checklist)。
  7. breaker_self_test 风控纯函数库可加载并自测通过(注入 1 正 1 负, 不写任何状态)。

用法:
  python3 scripts/check_exec_ready.py                 # mock:代码侧 readiness(默认)
  python3 scripts/check_exec_ready.py --mode real     # real:7 项全核, 缺项 exit 2
退出码: 0=就绪;2=有缺项/未就绪(打印缺项列表)。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

# 不 import easytrader_client(红线: 绝不构造真实客户端)。


def _read(rel: str) -> str:
    p = SCRIPT_DIR / rel
    try:
        return p.read_text(encoding="utf-8")
    except OSError:
        return ""


def check_filing(env) -> tuple[bool, str]:
    from exec_compliance import missing_filing_fields
    missing = missing_filing_fields(env)
    if missing:
        return False, "缺报备信息: " + ", ".join(missing)
    return True, "报备号/策略ID 已填"


def _auto_exec_config_path(env) -> Path:
    """自动执行配置路径:环境可覆盖(测试注入),默认数据仓 data/auto_exec.json。"""
    override = str(env.get("EXEC_AUTO_CONFIG") or "").strip()
    if override:
        return Path(override)
    try:
        from pick_repo import data_root  # noqa: PLC0415
        return Path(data_root()) / "data" / "auto_exec.json"
    except Exception:  # noqa: BLE001 - 数据仓解析失败时回落脚本同仓
        return SCRIPT_DIR.parent / "data" / "auto_exec.json"


def _real_config(env):
    """读 data/exec_real_config.json,返回 ``(配置 or None, 错误文本 or None)``。

    只读配置,不构造客户端、不触网;文件缺失返回 ``(None, None)``。
    **F2:不再吞 config_invalid**——配置文件内联密钥/坏 JSON 必须在 readiness 就 FAIL,
    否则会出现「readiness 绿、切 real 当天 load_executor_settings 失败」。
    """
    try:
        from broker.base import BrokerError  # noqa: PLC0415
        from broker.real_config import load_real_config  # noqa: PLC0415

        return load_real_config(env), None
    except BrokerError as exc:  # 配置非法:交给对应检查项如实报 FAIL
        return None, f"{exc.code}: {exc.message}"


def check_account(env) -> tuple[bool, str]:
    """账户号 + 资金/委托上限配置(设计 G20 第 2 项:账户资金/caps 合法)。"""
    real_cfg, cfg_error = _real_config(env)
    if cfg_error:
        return False, f"真实客户端配置文件非法: {cfg_error}"
    account = str(env.get("EXECUTOR_BROKER_ACCOUNT") or "").strip() \
        or (real_cfg.account_id if real_cfg else "")
    if not account:
        return False, "缺 EXECUTOR_BROKER_ACCOUNT(或配置文件 account_id)"
    path = _auto_exec_config_path(env)
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        return False, f"缺执行配置 {path}(real 前必须显式配置资金/委托上限)"
    except ValueError as exc:
        return False, f"执行配置不是合法 JSON: {path}: {exc}"
    if not isinstance(config, dict):
        return False, f"执行配置结构错误(应为对象): {path}"
    bad = []
    try:
        cap = float(config.get("daily_amount_cap"))
        if cap <= 0:
            bad.append(f"daily_amount_cap={cap}(必须 > 0)")
    except (TypeError, ValueError):
        bad.append(f"daily_amount_cap={config.get('daily_amount_cap')!r}(缺失/非数字)")
    try:
        max_orders = int(config.get("max_orders_per_day"))
        if max_orders < 1:
            bad.append(f"max_orders_per_day={max_orders}(必须 >= 1)")
    except (TypeError, ValueError):
        bad.append(f"max_orders_per_day={config.get('max_orders_per_day')!r}(缺失/非整数)")
    try:
        min_balance = float(config.get("min_balance"))
        if min_balance < 0:
            bad.append(f"min_balance={min_balance}(必须 >= 0)")
    except (TypeError, ValueError):
        bad.append(f"min_balance={config.get('min_balance')!r}(缺失/非数字)")
    # 输出脱敏:资金账号只留后 4 位(与 IO 日志/自测报告同口径),只 import 脱敏模块,
    # 不构造客户端(本脚本红线)。
    from broker import io_log  # noqa: PLC0415
    shown = io_log.mask_account(account)
    if bad:
        return False, f"账户 {shown} 已配置, 但上限配置不合法: " + "; ".join(bad)
    return True, (f"账户 {shown} 已配置; 单笔上限 {cap:.0f} 元, 每日 {max_orders} 单,"
                  f" 最低余额 {min_balance:.0f} 元")


def check_client_health(env) -> tuple[bool, str]:
    # 只核配置齐全, 不连接、不构造客户端(红线)。
    # 批 7:支持 data/exec_real_config.json(base_url + token_env 变量名);token 只核
    # 「该环境变量有值」,不打印值。
    # F2:判定必须与生产 fail-closed 同源——复用 resolve_real_credentials,
    # 配置非法(内联密钥/坏 JSON/坏 base_url)在这里就 FAIL,不出现“readiness 假通过”。
    real_cfg, cfg_error = _real_config(env)
    if cfg_error:
        return False, f"真实客户端配置文件非法: {cfg_error}"
    from broker.base import BrokerError  # noqa: PLC0415
    from broker.real_config import resolve_real_credentials  # noqa: PLC0415

    try:
        resolve_real_credentials(env, config=real_cfg)
    except BrokerError as exc:
        if exc.code == "config_missing":
            missing = [m for m in (exc.raw or {}).get("missing", [])
                       if str(m) != "EXECUTOR_BROKER_ACCOUNT"]
            if not missing:  # 只缺账户:归 account 项判,不在 client_health 重复报
                return True, "客户端 URL/Token 配置齐全(仅配置层,未连接;账户由 account 项判定)"
            return False, "缺客户端配置: " + ", ".join(str(m) for m in missing)
        return False, f"客户端配置非法({exc.code}): {exc.message}"
    source = "配置文件 + " if real_cfg is not None else ""
    return True, f"客户端 URL/Token 配置齐全({source}仅配置层,未连接)"


def check_rate_limit(_env) -> tuple[bool, str]:
    try:
        import exec_compliance as comp
    except Exception as exc:  # noqa: BLE001
        return False, f"合规模块加载失败: {exc}"
    if abs(comp.HARD_RATE_LIMIT - 15.0) > 1e-9:
        return False, f"合规硬上限异常: {comp.HARD_RATE_LIMIT}(期望 15)"
    # 默认参数可构造(不写状态;__post_init__ 只做校验)。
    try:
        comp.CompliancePolicy(state_path="/dev/null", business_date="19990101",
                              rate_per_sec=comp.DEFAULT_RATE_PER_SEC)
    except Exception as exc:  # noqa: BLE001
        return False, f"合规默认参数构造失败: {exc}"
    return True, (f"限速默认 {comp.DEFAULT_RATE_PER_SEC}/秒, 硬上限 {comp.HARD_RATE_LIMIT}/秒,"
                  f" 撤单率 {comp.CANCEL_RATE_LIMIT:.0%}(最小分母 {comp.MIN_CANCEL_DENOM})")


def check_log_retention(_env) -> tuple[bool, str]:
    archive = _read("archive_sim_trade_logs.py")
    retention = _read("check_sim_trade_retention.py")
    bad = []
    if "exec_audit_*.jsonl" not in archive:
        bad.append("archive_sim_trade_logs.py 未纳入 exec_audit_*.jsonl")
    if "exec_audit_*.jsonl" not in retention:
        bad.append("check_sim_trade_retention.py 未纳入 exec_audit_*.jsonl")
    # 批 7:券商 IO 日志同样属 5 年留存私密面(月度归档 + 留存连续性)。
    if "exec_broker_io_*.jsonl" not in archive:
        bad.append("archive_sim_trade_logs.py 未纳入 exec_broker_io_*.jsonl")
    if "exec_broker_io_*.jsonl" not in retention:
        bad.append("check_sim_trade_retention.py 未纳入 exec_broker_io_*.jsonl")
    # 批 7 返修:光看源码里出现 glob 字符串会「假覆盖」——实测走一遍真实月度文件名
    # (exec_broker_io_YYYYMM.jsonl)的收集路径,确认 collect_evidence 真能解析出月份,
    # 否则覆盖恒空(用 DATE_RE 8 位解析不到 6 位月份)。临时目录一次性,不碰 DB/审计/状态。
    import tempfile

    import check_sim_trade_retention as _ret
    try:
        with tempfile.TemporaryDirectory() as td:
            logs = Path(td) / "data" / "logs"
            logs.mkdir(parents=True)
            (logs / "exec_broker_io_202611.jsonl").write_text("", encoding="utf-8")
            (logs / "exec_broker_io_202612.jsonl").write_text("", encoding="utf-8")
            ev = _ret.collect_evidence(Path(td), skip_r2=True, max_age_days=2, today="20261203")
        if ev.get("broker_dates") != ["202611", "202612"]:
            bad.append(f"retention 无法解析月度券商 IO 文件名 exec_broker_io_YYYYMM.jsonl"
                       f"(实测 broker_dates={ev.get('broker_dates')!r})")
    except Exception as exc:  # noqa: BLE001 - 解析自检本身失败 = 覆盖不可信
        bad.append(f"retention 月度日志收集自检异常: {type(exc).__name__}: {exc}")
    if bad:
        return False, "; ".join(bad)
    return True, "归档/留存已纳入 exec_audit_*.jsonl + exec_broker_io_*.jsonl(月度实测解析 PASS)"


def check_reconcile(_env) -> tuple[bool, str]:
    bad = []
    if not (SCRIPT_DIR / "nextday_reconcile.py").exists():
        bad.append("缺 nextday_reconcile.py")
    if "stage != 'reconcile'" not in _read("export_sim_trade.py"):
        bad.append("export_sim_trade.py 未过滤 stage='reconcile'")
    if bad:
        return False, "; ".join(bad)
    # 真实调用一次 dry-run(临时空账本 + 空券商, 零写入): 确认对账代码路径可跑通且 blocking=0。
    # 2026-12-05 dry-run 零写改造后, reconcile dry-run 不再自动建 schema(未初始化库 →
    # sqlite3.Error);烟测改为在 tmp 下 init 一个一次性空库(用完即删, 不碰生产 data/)。
    # ⚠️ 诚实边界: 这里只证明「代码路径 + blocking=0」, 不含真实账户数据;
    #    真实账户的 blocking=0 必须在切换演练当日用 live 账本另跑(checklist 第 6 项)。
    try:
        from types import SimpleNamespace  # noqa: PLC0415
        import tempfile  # noqa: PLC0415
        import nextday_reconcile as rec  # noqa: PLC0415
        import sim_trade_db as rec_db  # noqa: PLC0415

        class _EmptyBroker:
            def today_entrusts(self):
                return []

            def today_trades(self):
                return []

            def positions(self):
                return []

        with tempfile.TemporaryDirectory(prefix="exec-ready-reconcile-smoke-") as _td:
            smoke_db = str(Path(_td) / "reconcile_smoke.db")
            rec_db.init_db(smoke_db).close()
            args = SimpleNamespace(
                date="19990101", db=smoke_db, log_dir=None, executor="mock",
                scenario="low_open", mock_state=None, dry_run=True, force=True,
                notify_dry_run=True, price_tolerance=rec.WARN_PRICE_TOL,
                include_legacy=False, steps_mode="off", steps_file=None)
            stats = rec.reconcile(args, broker=_EmptyBroker())
        blocking = int(stats.get("mismatch") or 0)
        if blocking:
            return False, f"对账 dry-run 烟测出现 {blocking} 条 mismatch(应为 0)"
    except Exception as exc:  # noqa: BLE001 - 自检失败即未就绪, 原样报错不猜
        return False, f"对账 dry-run 自检失败: {type(exc).__name__}: {exc}"
    return True, ("对账脚本在位, 公开导出已过滤 reconcile 行; "
                  "dry-run 真实调用 blocking=0(空账本烟测; live 账本须在切换演练当日另跑)")


def check_breaker_self_test(_env) -> tuple[bool, str]:
    try:
        import exec_risk
    except Exception as exc:  # noqa: BLE001
        return False, f"风控库加载失败: {exc}"
    ok_pass = exec_risk.check_amount(5000, 10000).ok
    ok_fail = not exec_risk.check_amount(20000, 10000).ok
    ok_breaker = exec_risk.breaker_active({}) is False
    if not (ok_pass and ok_fail and ok_breaker):
        return False, (f"风控自测异常: pass={ok_pass} fail={ok_fail} breaker={ok_breaker}")
    return True, "风控纯函数自测通过(金额 1 正 1 负, 熔断默认关)"


# (name, fn, required_in_mock): real 模式下全部 7 项必过;mock 模式只要求代码侧 4-7。
CHECKS = (
    ("filing", check_filing, False),
    ("account", check_account, False),
    ("client_health", check_client_health, False),
    ("rate_limit", check_rate_limit, True),
    ("log_retention", check_log_retention, True),
    ("reconcile", check_reconcile, True),
    ("breaker_self_test", check_breaker_self_test, True),
)


def run(mode: str = "mock", env=None) -> dict:
    """跑 7 项。返回 {mode, checks:[{name, ok, required, info, detail}], ready, missing}。

    必过口径:real = 7 项全必过;mock = 4-7 必过,1-3 只记 info(如实记录 ok, 不伪造成功)。
    任一必过项失败 ⇒ ready=False + 进 missing(CLI exit 2)。
    """
    source = os.environ if env is None else env
    checks = []
    missing = []
    for name, fn, required_in_mock in CHECKS:
        required = True if mode == "real" else required_in_mock
        try:
            ok, detail = fn(source)
        except Exception as exc:  # noqa: BLE001
            ok, detail = False, f"{type(exc).__name__}: {exc}"
        checks.append({"name": name, "ok": bool(ok), "required": required,
                       "info": not required, "detail": detail})
        if required and not ok:
            missing.append(f"{name}: {detail}")
    required_ok = all(c["ok"] for c in checks if c["required"])
    return {"mode": mode, "checks": checks, "ready": required_ok and not missing,
            "missing": missing}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="自动交易接真客户端 readiness 自检(G20,只读)")
    ap.add_argument("--mode", choices=("mock", "real"), default="mock",
                    help="mock=代码侧就绪(默认,不要求报备/账户);real=7 项全核")
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    args = ap.parse_args(argv)
    out = run(args.mode)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
    else:
        print(f"exec_ready mode={out['mode']} ready={out['ready']}")
        for c in out["checks"]:
            mark = "OK  " if c["ok"] else "FAIL"
            req = "必过" if c["required"] else "info"
            print(f"  [{mark}] {c['name']} ({req}): {c['detail']}")
        if out["missing"]:
            print("缺项:")
            for m in out["missing"]:
                print("  - " + m)
    return 0 if out["ready"] else 2


if __name__ == "__main__":
    sys.exit(main())