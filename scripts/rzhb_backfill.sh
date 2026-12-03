#!/bin/bash
# rzhb_backfill.sh - 两融余额当日单采（launchd T+1 08:00 定时，根治 a_fund_margin 滞后）
#
# 问题：两融余额（a_fund_margin，沪市融资余额）源 stock_margin_sse 是 SSE 官方 T+1 早晨
#   发布 T 日数据（非原误判的"盘后 18:00-19:00 发布"）。2026-07-29 调研铁证：
#   7-27/7-28 19:15 连续采不到 T 日（latest=前日），7-29 02:00 backfill 仍缺 7-28，
#   7-29 07:59 akshare 才有 7-28 -> 源 T+1 早晨（~08:00 前）才出 T 日数据。
#   T+1 08:00（开盘前 09:30 的 1.5h 前）SSE 已发布 -> 采到则当日上线。
#   原 19:15 采不到 T 日（源 T+1 早晨才出），原 23:00 更晚，2026-07-29 改 08:00 根治。
#
# 只做：单采两融指标（func=stock_margin_sse/szse 的 SERIES_FUNCS，collect_series
#   拉全量后 upsert，幂等）-> 采到 last_trading_day 当日新数据则重算情绪分 + 持
#   deploy 锁推送。轻量（几秒采集 + compute + export）。
#
# 注：两融属 SERIES_FUNCS（非 DATE_RANGE_FUNCS），不能用 collect_snapshot（会对
#   series func 全表求 sum 得错误值），必须用 collect_series 逐日入库后取当日行。
#
# 进程互斥：
#   - rzhb 锁 /tmp/trade_rzhb.lock（--nb 非阻塞）：防自身重复并发。
#   - deploy 锁 /tmp/trade_deploy.lock（阻塞）：串行化 git add/commit/push，与
#     update_all pipeline / intraday_snapshot / backfill / lhb 共享，避免撞 .git/index.lock。
#
# 非交易日：默认跳过。force 模式可绕过（手动补测）。
#
# 用法：bash scripts/rzhb_backfill.sh [force]
# 日志：data/logs/rzhb_backfill_YYYYMMDD_HHMM.log
set -uo pipefail
# 防脚本运行期间 mac 休眠（caffeinate 跟随脚本 PID，退出自动结束）
if [ "$(uname -s)" = "Darwin" ]; then
    caffeinate -i -w $$ >/dev/null 2>&1 &
fi

source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/lib/repo_paths.sh" || { echo "FATAL: repo_paths.sh missing" >&2; exit 2; }
resolve_repo "${BASH_SOURCE[0]}"
PY="$REPO/.venv/bin/python"
LOGDIR="$REPO/data/logs"
STAMP=$(date +%Y%m%d_%H%M)
LOG="$LOGDIR/rzhb_backfill_${STAMP}.log"
LOCK="/tmp/trade_rzhb.lock"

mkdir -p "$LOGDIR"
cd "$REPO"

# 自包装：首次调用经 with_lock.py --nb 持 rzhb 锁重跑自己，RZHB_LOCKED=1 防递归。
# 锁被占（上一轮还在跑）= stderr 提示 + exit 0 跳过。
if [ -z "${RZHB_LOCKED:-}" ]; then
  exec "$PY" "$REPO/scripts/with_lock.py" --nb "$LOCK" \
    env RZHB_LOCKED=1 bash "$0" "$@"
fi

echo "=== rzhb_backfill.sh 开始 $(date '+%Y-%m-%d %H:%M:%S') ===" | tee "$LOG"

# 刷新 schedule_stats.json：脚本退出时(trap EXIT)调用 gen_schedule_stats.py，
# 确保 rzhb 的 last_run/last_exit 及时更新到前端"执行统计"。
# 2026-07-23 事故：rzhb 退出不刷 stats，依赖其他任务(intraday/backfill/deploy)顺带刷新，
# 23:00 后无其他任务 -> schedule_stats.json rzhb last_run 停 7/22，前端展示滞后。
# 与 intraday_snapshot.sh L273 / backfill_metrics.sh L71 一致。失败不阻塞退出。
# 注：trap 在"结束"行 tee 后 exit 时触发，gen_stats 能读到完整"开始+结束"对正确配对。
refresh_stats() {
  "$PY" "$REPO/scripts/gen_schedule_stats.py" 2>&1 | tee -a "$LOG" | tail -1 \
    || echo "⚠ gen_schedule_stats.py 失败(退出码 $?)，不阻塞" | tee -a "$LOG"
  # 独立 push schedule_stats.json 到 main（2026-07-30 方案C+R2：gen_stats 后立即 push 绕过 deploy.sh 时序）
  bash "$REPO/scripts/push_schedule_stats.sh" || echo "⚠ push_schedule_stats 失败" | tee -a "$LOG"
}
trap refresh_stats EXIT

# 交易日闸门（与 update_all.sh / intraday_snapshot.sh / lhb_backfill.sh 同口径）
FORCE=0
[ "${1:-}" = "force" ] && FORCE=1
IS_TRADING=$("$PY" -c "from app.calendar import is_trading_day; print(1 if is_trading_day() else 0)" 2>/dev/null)
echo "交易日判断: IS_TRADING=${IS_TRADING:-unknown} FORCE=$FORCE" | tee -a "$LOG"
if [ "$IS_TRADING" != "1" ] && [ "$FORCE" != "1" ]; then
  echo "非交易日，跳过两融采集（force 可绕过）" | tee -a "$LOG"
  echo "=== rzhb_backfill.sh 结束（非交易日）$(date '+%Y-%m-%d %H:%M:%S') ===" | tee -a "$LOG"
  exit 0
fi

# 1) 单采两融当日（func=stock_margin_sse/szse 的 SERIES_FUNCS）
#    collect_series 拉全量历史逐日入库（幂等 upsert），再判断是否含 last_trading_day
#    当日行。T+1 08:00 紧跟源 T+1 早晨发布窗口，避开 17:50 update_all 的 T-1 滞后问题。
echo "-> 单采两融当日 (func=stock_margin_sse/szse) ..." | tee -a "$LOG"
"$PY" -c "
from app.collector import fetchers, runner
from app.collector.base import log_collect
from app.calendar import last_trading_day
import sys
date = last_trading_day()
if hasattr(date, 'strftime'):
    date = date.strftime('%Y%m%d')
cfg = fetchers.load_config()
MARGIN_FUNCS = {'stock_margin_sse', 'stock_margin_szse'}
ok = 0
has_today = False
for m in cfg.get('metrics', []):
    if not m.get('enabled') or m.get('type') == 'derived':
        continue
    if m.get('func') not in MARGIN_FUNCS:
        continue
    mid = m['id']
    try:
        rows, msg, src = fetchers.collect_series(m)
        if rows:
            runner.upsert_metrics_many(mid, rows, source=src)
            ok += 1
            if any(d == date for d, _ in rows):
                has_today = True
                log_collect(date, mid, 'ok', f'rzhb单采 {len(rows)} rows has {date}')
                print(f'[rzhb] {mid} ok ({len(rows)} rows, has {date})')
            else:
                log_collect(date, mid, 'ok', f'rzhb单采 {len(rows)} rows latest={rows[0][0]} (无{date})')
                print(f'[rzhb] {mid} ok ({len(rows)} rows, latest={rows[0][0]}, 暂无 {date})')
        else:
            log_collect(date, mid, 'error', msg)
            print(f'[rzhb] {mid} skip ({msg})')
    except Exception as e:
        log_collect(date, mid, 'error', str(e)[:150])
        print(f'[rzhb] {mid} exc: {e}')
print(f'[rzhb] date={date} ok={ok} has_today={has_today}')
sys.exit(0 if has_today else 1)
" 2>&1 | tee -a "$LOG"
COLLECT_RC=${PIPESTATUS[0]:-1}
echo "两融采集退出码=${COLLECT_RC}(0=采到当日新数据,非0=源未发布/为空)" | tee -a "$LOG"

if [ "$COLLECT_RC" -ne 0 ]; then
  echo "两融无当日新数据（源未发布或为空），跳过重算+推送" | tee -a "$LOG"
  echo "=== rzhb_backfill.sh 结束 $(date '+%Y-%m-%d %H:%M:%S') 退出码=0 ===" | tee -a "$LOG"
  exit 0
fi

# 2) 有新数据 -> 重算情绪分 + 持 deploy 锁推送（串行化 git，阻塞排队）
echo "-> 重算情绪分 ..." | tee -a "$LOG"
"$PY" -c "from app.compute import runner; runner.run()" 2>&1 | tee -a "$LOG"

# 3) 兜底/重跑轮防重复部署判断（2026-12-03, docs/ops/lhb-rzhb-guard-20261203.md）
# 与龙虎榜/期货同模式：再采到同一批数据却无条件重跑全量 export+deploy 会落进其他链的
#   并发写窗口（且纯属冗余计算）。判据（两条同时成立才跳过；缺一即按原逻辑 deploy）:
#   A 内容没变 = ①DB 现算 overview 载荷（剔除 collected_at/collect_health/signals_meta
#                易变字段）与 static-site/data/overview.json 逐字段一致；
#                ②DB 现算两融指标（func=stock_margin_sse/szse，即 a_fund_margin）日序列与
#                static-site/data/a-stock-all.json 中同名 metrics[].data 逐位一致
#                （前端「大盘→A股→资金面」分组图直接渲染该序列，overview 只带 KPI 当日值）;
#   B 已上线   = deploy_fail_state.json 的 last_success_at 不早于 overview.json 与
#                a-stock-all.json 的最大 mtime。
# 逃生: RZHB_DEPLOY_GUARD_DISABLE=1 强制走原逻辑（手工补部署等场景）。
RUN_DEPLOY=1
if [ "${RZHB_DEPLOY_GUARD_DISABLE:-}" = "1" ]; then
  echo "ℹ RZHB_DEPLOY_GUARD_DISABLE=1: 跳过防重复部署判断, 按原逻辑 deploy" | tee -a "$LOG"
else
  "$PY" "$REPO/scripts/check_lhb_rzhb_deploy_needed.py" --chain rzhb \
    --data-dir "$REPO/static-site/data" \
    --state-file "$REPO/data/deploy_fail_state.json" 2>&1 | tee -a "$LOG"
  GUARD_RC=${PIPESTATUS[0]}
  if [ "$GUARD_RC" -eq 0 ]; then
    echo "→ 本轮无新增可发布两融数据（与已上线产物一致且已成功部署）, 跳过重复 deploy（避免并发写竞态）" | tee -a "$LOG"
    RUN_DEPLOY=0
  else
    echo "→ 两融产物有变化/未确认已上线（判定退出码=${GUARD_RC}）, 按原规则推送 deploy ..." | tee -a "$LOG"
  fi
fi

# #149 方案①(2026-10-02): 外层 deploy 锁去掉, deploy.sh 段1 锁外可并发, 段2 git 内部锁串行
DEPLOY_RC=0
if [ "$RUN_DEPLOY" -eq 1 ]; then
  echo "-> 推送 deploy rzhb（export+R2 锁外并发, git 段内部锁串行）..." | tee -a "$LOG"
  bash "$REPO/scripts/deploy.sh" rzhb 2>&1 | tee -a "$LOG"
  DEPLOY_RC=${PIPESTATUS[0]}
  [ "$DEPLOY_RC" -ne 0 ] && echo "✗ deploy 失败 (rc=$DEPLOY_RC)" | tee -a "$LOG"
fi

echo "=== rzhb_backfill.sh 结束 $(date '+%Y-%m-%d %H:%M:%S') deploy=$DEPLOY_RC ===" | tee -a "$LOG"
exit "$DEPLOY_RC"
