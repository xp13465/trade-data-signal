#!/bin/bash
# futures_backfill.sh - 期货机构持仓当日单采（定时 19:45 + 21:20 兜底，根治期货 46h 滞后）
#
# 问题：CFFEX 股指期货（IF/IC/IH/IM）前20名会员持仓次日约 20:00 后才发布当日数据，
#   17:50 update_all 采不到 -> 第三日才采到，滞后最久 46h。19:45 先采一次；
#   CFFEX 约 20:00 后才发布完整数据，21:20 兜底复查 -> 滞后 ≈1.3h。
#
# 只做：期货 collect_daily(当日) + compute_accuracy -> (有新数据则) 持 deploy 锁推送。
#   等价于 pipeline.sh futures，但加自身互斥 + 交易日闸门 + 19:45 / 21:20 定时。
#   不跑 compute_runner（期货 accuracy 已在本步算，export 直接读 DB，与 pipeline futures DO_COMPUTE=0 一致）。
#
# 进程互斥：
#   - futures 锁 /tmp/trade_futures.lock（--nb 非阻塞）：防自身重复并发。
#   - deploy 锁 /tmp/trade_deploy.lock（阻塞）：串行化 git，与 20:00 backfill / 20:07 etf /
#     update_all pipeline 共享，避免撞 .git/index.lock。20:00-20:07 密集时段 deploy.lock
#     排队，各自 ExitTimeOut 给足（plist 设 3600s）。
#
# 非交易日：默认跳过。force 模式可绕过（手动补测）。
#
# 用法：bash scripts/futures_backfill.sh [force]
# 日志：data/logs/futures_backfill_YYYYMMDD_HHMM.log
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
LOG="$LOGDIR/futures_backfill_${STAMP}.log"
LOCK="/tmp/trade_futures.lock"

mkdir -p "$LOGDIR"
cd "$REPO"

# 自包装：首次调用经 with_lock.py --nb 持 futures 锁重跑自己，FUTURES_LOCKED=1 防递归。
# 锁被占（上一轮还在跑）= stderr 提示 + exit 0 跳过。
if [ -z "${FUTURES_LOCKED:-}" ]; then
  exec "$PY" "$REPO/scripts/with_lock.py" --nb "$LOCK" \
    env FUTURES_LOCKED=1 bash "$0" "$@"
fi

echo "=== futures_backfill.sh 开始 $(date '+%Y-%m-%d %H:%M:%S') ===" | tee "$LOG"

# 交易日闸门（与 update_all.sh / intraday_snapshot.sh 同口径）
FORCE=0
[ "${1:-}" = "force" ] && FORCE=1
IS_TRADING=$("$PY" -c "from app.calendar import is_trading_day; print(1 if is_trading_day() else 0)" 2>/dev/null)
echo "交易日判断: IS_TRADING=${IS_TRADING:-unknown} FORCE=$FORCE" | tee -a "$LOG"
if [ "$IS_TRADING" != "1" ] && [ "$FORCE" != "1" ]; then
  echo "非交易日，跳过期货采集（force 可绕过）" | tee -a "$LOG"
  echo "=== futures_backfill.sh 结束（非交易日）$(date '+%Y-%m-%d %H:%M:%S') ===" | tee -a "$LOG"
  exit 0
fi

# 1) 期货 collect_daily(当日) + compute_accuracy（镜像 runner.py futures step）
#    collect_daily 返回空 = 源未发布/非交易日 -> 跳过 deploy。
echo "-> 采集期货机构持仓当日 + compute_accuracy ..." | tee -a "$LOG"
"$PY" -c "
from app.calendar import last_trading_day
from app.collector import futures_position as fp
from app.compute.futures_position import compute_accuracy
import sys
date = last_trading_day()
if hasattr(date, 'strftime'):
    date = date.strftime('%Y%m%d')
try:
    res = fp.collect_daily(date)
except Exception as e:
    print(f'[futures] {date} collect_daily exc: {e}')
    sys.exit(1)
if not res:
    print(f'[futures] {date}: no data (源未发布/非交易日)')
    sys.exit(1)
combos = sum(len(v) for v in res.values())
vlist = ', '.join(sorted(res.keys()))
print(f'[futures] {date}: collected {combos} variety-role combos ({vlist})')
try:
    n = compute_accuracy(date=date)
    print(f'[futures] accuracy: {n} rows')
except Exception as e:
    print(f'[futures] accuracy fail: {e}')
sys.exit(0)
" 2>&1 | tee -a "$LOG"
COLLECT_RC=${PIPESTATUS[0]:-1}
echo "期货采集退出码=${COLLECT_RC}(0=有新数据,非0=源未发布/为空)" | tee -a "$LOG"

if [ "$COLLECT_RC" -ne 0 ]; then
  echo "期货无新数据（源未发布或为空），跳过推送" | tee -a "$LOG"
  echo "=== futures_backfill.sh 结束 $(date '+%Y-%m-%d %H:%M:%S') 退出码=0 ===" | tee -a "$LOG"
  exit 0
fi

# 2) 兜底轮防重复部署判断（2026-12-03, docs/ops/futures-fallback-skip-deploy-20261203.md）
# 病灶: 12-02 21:20 兜底轮在主跑 19:45 已成功部署后**再次**采到同一批数据并无条件重跑
#   deploy（全量重算 index + 全站 export）,运行期与 turnover/fund_nav 自愈并发写同一批
#   static-site/data 产物 ⇒ 复检 track_score_map_vs_index 报 1364 对不一致, deploy 中止。
# 判据（两条同时成立才跳过；缺一即按原逻辑 deploy, fail-safe）:
#   A 内容没变 = DB 现算的期货三件产物载荷与 $REPO/static-site/data 已生成产物逐字段一致;
#   B 已上线   = deploy_fail_state.json 的 last_success_at 不早于三件产物 mtime
#                （堵住「export 写完但 git push 失败」也满足 A 的洞）。
# 逃生: FUTURES_DEPLOY_GUARD_DISABLE=1 强制走原逻辑（手工补部署等场景）。
RUN_DEPLOY=1
if [ "${FUTURES_DEPLOY_GUARD_DISABLE:-}" = "1" ]; then
  echo "ℹ FUTURES_DEPLOY_GUARD_DISABLE=1: 跳过兜底防重复部署判断, 按原逻辑 deploy" | tee -a "$LOG"
else
  "$PY" "$REPO/scripts/check_futures_deploy_needed.py" \
    --data-dir "$REPO/static-site/data" \
    --state-file "$REPO/data/deploy_fail_state.json" 2>&1 | tee -a "$LOG"
  GUARD_RC=${PIPESTATUS[0]}
  if [ "$GUARD_RC" -eq 0 ]; then
    echo "→ 兜底轮无新增可发布期货数据（与已上线产物一致且已成功部署）, 跳过重复 deploy（避免并发写竞态）" | tee -a "$LOG"
    RUN_DEPLOY=0
  else
    echo "→ 期货产物有变化/未确认已上线（判定退出码=${GUARD_RC}）, 按原规则推送 deploy ..." | tee -a "$LOG"
  fi
fi

# 有新数据时推送（#149 方案① 2026-10-02: 外层 deploy 锁已去掉, deploy.sh 段1 锁外可并发,
# 段2 git 由 deploy.sh 内部自持 /tmp/trade_deploy.lock 串行化; 不再排队等锁超时跳过)
DEPLOY_RC=0
if [ "$RUN_DEPLOY" -eq 1 ]; then
  echo "-> 推送 deploy futures（export+R2 锁外并发, git 段内部锁串行）..." | tee -a "$LOG"
  bash "$REPO/scripts/deploy.sh" futures 2>&1 | tee -a "$LOG"
  DEPLOY_RC=${PIPESTATUS[0]}
  [ "$DEPLOY_RC" -ne 0 ] && echo "✗ deploy 失败 (rc=$DEPLOY_RC)" | tee -a "$LOG"
fi

echo "=== futures_backfill.sh 结束 $(date '+%Y-%m-%d %H:%M:%S') deploy=$DEPLOY_RC ===" | tee -a "$LOG"

# 刷新 schedule_stats.json（2026-07-24 方案A根治：从 deploy.sh:72 移到此处，在"结束"行后调用，
# gen_stats 能读到完整"开始+结束"对，正确配对当前任务 exit/dur，不再 pending null）
"$PY" "$REPO/scripts/gen_schedule_stats.py" 2>&1 | tee -a "$LOG" \
  || echo "⚠ gen_schedule_stats.py 失败(退出码 $?)，不阻塞" | tee -a "$LOG"

# 独立 push schedule_stats.json 到 main（2026-07-30 方案C+R2：gen_stats 后立即 push 绕过 deploy.sh 时序）
bash "$REPO/scripts/push_schedule_stats.sh" || echo "⚠ push_schedule_stats 失败" | tee -a "$LOG"

exit "$DEPLOY_RC"
