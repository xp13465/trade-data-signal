#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""#327 每日 23:25 拉 /api/err/stats, ≥20 条同一错误采样 → notify --severe + alert_ledger 行。

调用方: schedule_monitor.sh 在 ~23:25 窗口（±5min）调度（不限交易日）。
鉴权: 复用 worker /api/err/stats 的 X-Admin-Pwd（同 FEEDBACK_ADMIN_PASSWORD secret, 留言管理端先例）。
  · secret 从 env ERR_STATS_ADMIN_PWD 读（云上 systemd unit EnvironmentFile 注入;
    缺省回退 env FEEDBACK_ADMIN_PASSWORD 便于复用既有 secret）。
  · 两者均缺则跳过本轮（不告警, 日志说明）。
阈值: alert_denoise_rules.FE_ERR_SEVERE_THRESHOLD（默认 20, 同源常量）。
去重: notify --dedup-key fe-err|<YYYYMMDD>|<md5>（alert_state 6h 窗 severe 默认去重;
      alert_denoise_rules.FE_ERR_DEDUP_KEY_PREFIX 同源）。
台账: data/alerts/alert_ledger.jsonl 追加一行 `fe-err|<md5>|<count>|<date>`（供排障反查）。

红线（§5.9 三验齐）:
  · 问题真实: 前端零错误捕获（researcher §1.1 实测 rc=1）+ KV 计数入口已建（worker err_report.js）
  · 根因定位: 数据流"前端 → KV → 无人读"; 本脚本补"读+告警"环节
  · 修复机制可达: schedule_monitor 已是告警链主调度, 加 23:25 子任务拉 stats 超阈值 severe,
    走既有 notify --severe + alert_denoise 去重（与 R7 同口径）→ 必然生效

禁发通知（红线）: 本脚本仅在云上由 schedule_monitor 调度时才真调 notify;
  本机单测/pytest 必须打桩（--dry-run / monkeypatch subprocess）, 禁真发邮件/飞书（§23.2 / L48）。
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    import alert_denoise_rules as adr
except ImportError:  # 单测可打桩
    adr = None

TZ_SHANGHAI = ZoneInfo("Asia/Shanghai")
sys.path.insert(0, str(Path(__file__).absolute().parent))
from pick_repo import data_root  # noqa: E402  (#384 批5: 数据根唯一权威入口)
# #384 批5: 原 .resolve() 会穿透 trade-data/scripts symlink 落到代码树(trade), 读陈旧台账;
# 改 data_root()(env REPO → 布局派生)保证读到调用侧数据树。
REPO = data_root()
STATS_URL_DEFAULT = "https://ss.fx8.store/api/err/stats"
ALERT_LEDGER_NAME = "alert_ledger.jsonl"
NOTIFY_PY = REPO / "scripts" / "notify.py"
TIMEOUT_FETCH = 15
TIMEOUT_NOTIFY = 60

# 2026-11-30 体检 P1-2: 静默跳过守卫。
# 现状是「缺 secret / 拉取失败 → print 一行 → return 0」，30 天没人发现。这里用状态文件
# 记「连续跳过天数」，第 2 个连续自然日起发一次 warning（dedup 7 天防重复），恢复后清零
# 并把一条 [恢复] 并入当日摘要（不单独发邮件）。
SKIP_STATE_NAME = "fe_err_skip_state.json"
SKIP_WARN_DAYS = 2
SKIP_DEDUP_KEY = "fe_err_unconfigured"
SKIP_DEDUP_WINDOW = 7 * 86400


def _now_sh() -> datetime:
    """当前上海时间（单测可 monkeypatch 冻结运行日, L51）。"""
    return datetime.now(TZ_SHANGHAI)


def _today_sh() -> str:
    return _now_sh().strftime("%Y%m%d")


def _today_day() -> str:
    return _now_sh().strftime("%Y-%m-%d")


def _today_iso() -> str:
    return _now_sh().isoformat()


def _to_int(value, default: int = 0) -> int:
    """F2(审查): 状态文件「合法 JSON 但字段类型坏」不得抛 ValueError —— 坏值按 default。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _skip_state_path() -> Path:
    """优先落运行数据树(env REPO, 云上=/home/ubuntu/code/trade-data), 与告警台账同树。"""
    return Path(os.environ.get("REPO") or REPO) / "data" / "alerts" / SKIP_STATE_NAME


def _load_skip_state() -> dict:
    try:
        state = json.loads(_skip_state_path().read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as e:  # noqa: BLE001 — 状态坏了不阻塞主流程
        print(f"[warn] 读取 fe_err_skip_state 失败(按空状态处理): {e}", file=sys.stderr)
        return {}


def _save_skip_state(state: dict) -> None:
    try:
        path = _skip_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] 写 fe_err_skip_state 失败(不阻塞): {e}", file=sys.stderr)


def _notify_skip_warning(ns, streak: int, reason: str) -> bool:
    """连续跳过 ≥2 天发一次 warning（dedup 7 天）。返回是否已处置。"""
    subject = f"[告警] fe-err 前端错误监控连续 {streak} 天未成功"
    body = (
        f"前端运行时错误日检已连续 {streak} 天没有成功读取 /api/err/stats（原因: {reason}）。<br>"
        "影响: 线上 JS pageerror/CSP 错误零运行时告警。<br>"
        "处置: 云上 .env 注入 ERR_STATS_ADMIN_PWD（值 = worker FEEDBACK_ADMIN_PASSWORD），"
        "下一轮 23:25 自动恢复；若本机拿不到 secret 值，找用户从 Cloudflare 控制台/wrangler 取。<br>"
        f"状态文件: {_skip_state_path()}"
    )
    fd, rf = tempfile.mkstemp(prefix="fe_err_guard_", suffix=".json")
    os.close(fd)
    try:
        subprocess.run(
            [sys.executable, str(ns.notify_bin), subject, body,
             "--tier", "warning", "--from-prefix", "[告警·聚合]",
             "--dedup-key", SKIP_DEDUP_KEY, "--dedup-window", str(SKIP_DEDUP_WINDOW),
             "--result-file", rf],
            input=None, text=True, capture_output=True,
            timeout=TIMEOUT_NOTIFY, check=False,
        )
        status = None
        try:
            status = json.loads(Path(rf).read_text(encoding="utf-8")).get("status")
        except Exception:  # noqa: BLE001 — 结果文件缺失按未处置处理(下轮重试)
            pass
        # suppressed = 7 天内已告警过(dedup 生效)也算已处置; failed 则下轮重试
        return status in ("sent", "digested", "suppressed")
    except Exception as e:  # noqa: BLE001
        print(f"[warn] fe-err 连续跳过 warning 发送失败(下轮重试): {e}", file=sys.stderr)
        return False
    finally:
        try:
            os.unlink(rf)
        except OSError:
            pass


def _record_skip(reason: str, ns, dry_run: bool = False) -> None:
    """记录一次跳过；连续 ≥2 天起只发一次 warning（状态机 + dedup 双保险）。"""
    if dry_run:
        return
    state = _load_skip_state()
    today = _today_day()
    last = str(state.get("last_skip_day") or "")
    streak = _to_int(state.get("streak"), 0)
    if last == today:
        # 同日多次（理论上 23:25 一天只有一次）不重复累加
        pass
    else:
        try:
            prev_day = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        except ValueError:
            prev_day = ""
        streak = streak + 1 if last == prev_day else 1
    state.update(streak=streak, last_skip_day=today, reason=reason,
                 last_skip_ts=_today_iso())
    if streak >= SKIP_WARN_DAYS and not state.get("warned"):
        if _notify_skip_warning(ns, streak, reason):
            state["warned"] = True
            state["warned_day"] = today
    _save_skip_state(state)


def _record_success(ns, dry_run: bool = False) -> None:
    """成功拉取后清零；若此前发过 warning，补一条 [恢复] 并入当日摘要（不单独发邮件）。"""
    if dry_run:
        return
    state = _load_skip_state()
    was_warned = bool(state.get("warned"))
    had_skip = _to_int(state.get("streak"), 0) > 0
    if not had_skip and not was_warned:
        return
    recovered_ok = True
    if was_warned:
        fd, rf = tempfile.mkstemp(prefix="fe_err_recover_", suffix=".json")
        os.close(fd)
        try:
            subprocess.run(
                [sys.executable, str(ns.notify_bin),
                 "[恢复] fe-err 前端错误监控已恢复",
                 f"fe-err 前端错误监控已恢复成功读取 /api/err/stats（此前连续跳过 "
                 f"{state.get('streak')} 天, 原因: {state.get('reason')}）。无需操作。",
                 "--from-prefix", "[恢复]", "--result-file", rf],
                text=True, capture_output=True, timeout=TIMEOUT_NOTIFY, check=False,
            )
            try:
                status = json.loads(Path(rf).read_text(encoding="utf-8")).get("status")
            except Exception:  # noqa: BLE001
                status = None
            recovered_ok = status in ("sent", "digested", "suppressed")
        except Exception as e:  # noqa: BLE001
            recovered_ok = False
            print(f"[warn] fe-err 恢复通知失败(下轮成功再补): {e}", file=sys.stderr)
        finally:
            try:
                os.unlink(rf)
            except OSError:
                pass
        if not recovered_ok:
            return
    print(f"[fe-err] 恢复: 此前连续跳过 {state.get('streak')} 天, 状态清零")
    _save_skip_state({"streak": 0, "last_skip_day": None, "warned": False,
                      "last_recovery_day": _today_day(), "last_recovery_ts": _today_iso()})


def fetch_stats(url: str, admin_pwd: str, days: int = 1, limit: int = 100) -> dict:
    """curl /api/err/stats 带 X-Admin-Pwd header, 返回 JSON dict。失败抛异常。"""
    full = f"{url}?days={days}&limit={limit}"
    req = urllib.request.Request(full, headers={
        "X-Admin-Pwd": admin_pwd,
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36",
    })
    with urllib.request.urlopen(req, timeout=TIMEOUT_FETCH) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    return json.loads(body)


def _md5_short(s: str) -> str:
    import hashlib
    return hashlib.md5(s.encode("utf-8", errors="replace")).hexdigest()[:12]


def _ledger_path() -> Path:
    """按 env REPO 落运行数据树(云上=trade-data), 与 notify 的 _ledger_path 同口径。

    此前用文件位置推导(REPO 常量=trade-data-signal), 云上会写到非活跃树, 台账看不到 fe-err 行。
    """
    return Path(os.environ.get("REPO") or REPO) / "data" / "alerts" / ALERT_LEDGER_NAME


def _write_ledger(md5: str, count: int, date_str: str) -> None:
    try:
        path = _ledger_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"fe-err|{md5}|{count}|{date_str}\n")
    except Exception as e:
        print(f"[warn] 写 alert_ledger 失败(不阻塞): {e}", file=sys.stderr)


def build_dedup_key(date_str: str, md5: str) -> str:
    prefix = getattr(adr, "FE_ERR_DEDUP_KEY_PREFIX", "fe-err|") if adr else "fe-err|"
    return f"{prefix}{date_str}|{md5}"


def run(args=None) -> int:
    p = argparse.ArgumentParser(description="#327 每日拉 /api/err/stats 超阈值告警")
    p.add_argument("--url", default=os.environ.get("ERR_STATS_URL", STATS_URL_DEFAULT))
    p.add_argument("--admin-pwd", default=os.environ.get("ERR_STATS_ADMIN_PWD")
                   or os.environ.get("FEEDBACK_ADMIN_PASSWORD", ""))
    p.add_argument("--days", type=int, default=1)
    p.add_argument("--limit", type=int, default=100)
    p.add_argument("--threshold", type=int,
                   default=getattr(adr, "FE_ERR_SEVERE_THRESHOLD", 20) if adr else 20)
    p.add_argument("--dry-run", default="0", choices=("0", "1"),
                   help="1=只解析+打印不真调 notify/不写台账（单测用）; 0=生产真发（默认）")
    p.add_argument("--notify-bin", default=str(NOTIFY_PY))
    p.add_argument("--guard", default="0", choices=("0", "1"),
                   help="1=启用「连续跳过」状态机 + 恢复通知(生产由 schedule_monitor 传);"
                        "0=纯读取(本机/单测默认, 不写状态、不发任何通知)")
    ns = p.parse_args(args)

    _dry = ns.dry_run == "1"
    # F7(审查): 测试环境用 FE_ERR_GUARD_DISABLE=1 关死状态机/通知(conftest 默认设),
# 防全量测试在带真实配置的树里误发 warning/恢复(L48)。
    _guarded = (ns.guard == "1" and not _dry
                and os.environ.get("FE_ERR_GUARD_DISABLE") != "1")
    if not ns.admin_pwd:
        print("[fe-err] 未配置 ERR_STATS_ADMIN_PWD/FEEDBACK_ADMIN_PASSWORD, 跳过本轮")
        if _guarded:
            _record_skip("未配置 ERR_STATS_ADMIN_PWD/FEEDBACK_ADMIN_PASSWORD", ns)
        return 0
    try:
        stats = fetch_stats(ns.url, ns.admin_pwd, days=ns.days, limit=ns.limit)
    except Exception as e:
        print(f"[fe-err] 拉 stats 失败(不阻塞): {e}", file=sys.stderr)
        if _guarded:
            _record_skip(f"拉取 /api/err/stats 失败: {type(e).__name__}", ns)
        return 0
    errors = stats.get("errors") or []
    if not errors:
        print(f"[fe-err] 当日零错误样本, 不告警 (generated_at={stats.get('generated_at')})")
        if _guarded:
            _record_success(ns)
        return 0

    date_str = _today_sh()
    triggered = [e for e in errors if int(e.get("count") or 0) >= ns.threshold]
    if not triggered:
        top = errors[0]
        print(f"[fe-err] 当日最高 count={top.get('count')} < 阈值 {ns.threshold}, 不告警 "
              f"(msg={top.get('message','')[:60]!r})")
        if _guarded:
            _record_success(ns)
        return 0

    print(f"[fe-err] {len(triggered)} 条错误超阈值({ns.threshold}), 触发 severe")
    for e in triggered:
        msg = e.get("message") or ""
        filename = e.get("filename") or ""
        count = int(e.get("count") or 0)
        md5 = _md5_short(f"{msg}|{filename}")
        dedup_key = build_dedup_key(date_str, md5)
        body = (
            f"[前端错误汇总 #{date_str}] 同一错误采样计数 ≥ {ns.threshold}\n"
            f"  message: {msg[:200]}\n"
            f"  filename: {filename[:200]}\n"
            f"  build_id: {e.get('build_id','')}\n"
            f"  count(1%采样): {count}\n"
            f"  first_ts: {e.get('first_ts','')}\n"
            f"  last_ts: {e.get('last_ts','')}\n"
            f"  排障: wrangler kv key list --binding=SUBSCRIBE_KV --prefix=fe-err:\n"
            f"  来源: schedule_monitor 23:25 轮 check_fe_err_stats.py"
        )
        if ns.dry_run == "1":
            print(f"[fe-err dry-run] dedup_key={dedup_key} count={count} msg={msg[:60]!r}")
            continue
        # 真调 notify --severe（云上 schedule_monitor 调度时才走此分支）
        # F0(2026-11-30 审查): notify CLI 只有 positional subject/body, 无 --subject;
        # 旧写法 rc=2 静默失败且台账照写=假绿。改为 positional + --result-file 判真送达,
        # 未送达不写台账(避免"台账像发过")。
        fd, rf = tempfile.mkstemp(prefix="fe_err_severe_", suffix=".json")
        os.close(fd)
        delivered = False
        try:
            subprocess.run(
                [sys.executable, str(ns.notify_bin),
                 f"[前端错误汇总] {msg[:40]} ×{count}", body,
                 "--severe", "--dedup-key", dedup_key, "--result-file", rf],
                text=True, capture_output=True,
                timeout=TIMEOUT_NOTIFY, check=False,
            )
            try:
                status = json.loads(Path(rf).read_text(encoding="utf-8")).get("status")
            except Exception:  # noqa: BLE001
                status = None
            delivered = status in ("sent", "digested", "suppressed")
            if not delivered:
                print(f"[fe-err] notify 未送达(status={status}), 本轮不写台账, 下轮重试",
                      file=sys.stderr)
        except Exception as e2:
            print(f"[fe-err] notify 调用失败(不阻塞): {e2}", file=sys.stderr)
        finally:
            try:
                os.unlink(rf)
            except OSError:
                pass
        if delivered:
            _write_ledger(md5, count, date_str)
    if _guarded:
        _record_success(ns)
    return 0


if __name__ == "__main__":
    sys.exit(run())
