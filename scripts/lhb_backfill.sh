#!/bin/bash
# lhb_backfill.sh - 龙虎榜当日单采（定时 18:50 + 19:30 兜底，根治 lhb_count 46h 滞后）
#
# 问题：龙虎榜（lhb_count / lhb_inst_net）东财约 18:00 后才发布完整当日数据，
#   17:50 update_all 采不到（<18:00 或仅部分值，如 0710@16:45 得 62 而完整值 105）；
#   backfill 不补（stock_lhb_detail_em 不在 SERIES_FUNCS）-> 滞后最久 46h。
#   18:50 单采当日（数据已完整）-> 滞后 ≈0.8h。
#
# 只做：单采 group=lhb 的指标（lhb_count / lhb_inst_net）当日值 -> (有新数据则)
#   重算情绪分 + 持 deploy 锁推送。轻量（几秒采集 + compute + export）。
#
# 进程互斥：
#   - lhb 锁 /tmp/trade_lhb.lock（--nb 非阻塞）：防自身重复并发。
#   - deploy 锁 /tmp/trade_deploy.lock（阻塞）：串行化 git add/commit/push，与
#     update_all pipeline / intraday_snapshot / backfill 共享，避免撞 .git/index.lock。
#
# 非交易日：默认跳过。force 模式可绕过（手动补测）。
#
# 用法：bash scripts/lhb_backfill.sh [force]
# 日志：data/logs/lhb_backfill_YYYYMMDD_HHMM.log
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
LOG="$LOGDIR/lhb_backfill_${STAMP}.log"
LOCK="/tmp/trade_lhb.lock"

mkdir -p "$LOGDIR"
cd "$REPO"

# 自包装：首次调用经 with_lock.py --nb 持 lhb 锁重跑自己，LHB_LOCKED=1 防递归。
# 锁被占（上一轮还在跑）= stderr 提示 + exit 0 跳过。
if [ -z "${LHB_LOCKED:-}" ]; then
  exec "$PY" "$REPO/scripts/with_lock.py" --nb "$LOCK" \
    env LHB_LOCKED=1 bash "$0" "$@"
fi

echo "=== lhb_backfill.sh 开始 $(date '+%Y-%m-%d %H:%M:%S') ===" | tee "$LOG"

# 交易日闸门（与 update_all.sh / intraday_snapshot.sh 同口径）
FORCE=0
[ "${1:-}" = "force" ] && FORCE=1
IS_TRADING=$("$PY" -c "from app.calendar import is_trading_day; print(1 if is_trading_day() else 0)" 2>/dev/null)
echo "交易日判断: IS_TRADING=${IS_TRADING:-unknown} FORCE=$FORCE" | tee -a "$LOG"
if [ "$IS_TRADING" != "1" ] && [ "$FORCE" != "1" ]; then
  echo "非交易日，跳过龙虎榜采集（force 可绕过）" | tee -a "$LOG"
  echo "=== lhb_backfill.sh 结束（非交易日）$(date '+%Y-%m-%d %H:%M:%S') ===" | tee -a "$LOG"
  exit 0
fi

# 1) 单采龙虎榜当日（group=lhb：lhb_count / lhb_inst_net）
#    collect_snapshot 对 DATE_RANGE_FUNCS 传 start_date=end_date=date 单日采；
#    18:50 数据已完整发布，避开 17:50 的部分值问题。
echo "-> 单采龙虎榜当日 (group=lhb) ..." | tee -a "$LOG"
"$PY" -c "
from app.collector import fetchers, runner
from app.collector.base import log_collect
from app.calendar import last_trading_day
import sys
date = last_trading_day()
if hasattr(date, 'strftime'):
    date = date.strftime('%Y%m%d')
cfg = fetchers.load_config()
ok = fail = 0
for m in cfg.get('metrics', []):
    if not m.get('enabled') or m.get('group') != 'lhb':
        continue
    mid = m['id']
    try:
        val, msg = fetchers.collect_snapshot(m, date)
        if val is not None:
            runner.upsert_metric(date, mid, val)
            ok += 1
            log_collect(date, mid, 'ok', f'lhb单采 {val:.4g}')
            print(f'[lhb] {mid} = {val:.4g}')
        else:
            fail += 1
            log_collect(date, mid, 'error', msg)
            print(f'[lhb] {mid} fail: {msg}')
    except Exception as e:
        fail += 1
        log_collect(date, mid, 'error', str(e)[:150])
        print(f'[lhb] {mid} exc: {e}')
print(f'[lhb] date={date} ok={ok} fail={fail}')
sys.exit(0 if ok > 0 else 1)
" 2>&1 | tee -a "$LOG"
COLLECT_RC=${PIPESTATUS[0]}
echo "龙虎榜采集退出码=${COLLECT_RC:-?}(0=有新数据,非0=源未发布/为空)" | tee -a "$LOG"

if [ "$COLLECT_RC" -ne 0 ]; then
  echo "龙虎榜无新数据（源未发布或为空），跳过重算+推送" | tee -a "$LOG"
  echo "=== lhb_backfill.sh 结束 $(date '+%Y-%m-%d %H:%M:%S') 退出码=0 ===" | tee -a "$LOG"
  exit 0
fi

# 2) 有新数据 -> 重算情绪分 + 持 deploy 锁推送（串行化 git，阻塞排队）
echo "-> 重算情绪分 ..." | tee -a "$LOG"
"$PY" -c "from app.compute import runner; runner.run()" 2>&1 | tee -a "$LOG"

# 3) 兜底轮防重复部署判断（2026-12-03, docs/ops/lhb-rzhb-guard-20261203.md）
# 病灶同期货 12-02 21:34：兜底轮再采到同一批数据却无条件重跑全量 export+deploy，
#   落进其他链（turnover 21:25 / fund_nav 自愈 21:27-21:32）的并发写窗口 ⇒ 校验竞态阻断。
# 判据（两条同时成立才跳过；缺一即按原逻辑 deploy, fail-safe）:
#   A 内容没变 = ①DB 现算 overview 载荷（剔除 collected_at/collect_health/signals_meta
#                易变字段）与 static-site/data/overview.json 逐字段一致；
#                ②DB 现算 group=lhb 指标（lhb_count/lhb_inst_net）日序列与
#                static-site/data/a-stock-all.json 中同名 metrics[].data 逐位一致
#                （前端「大盘→A股→龙虎榜」分组图直接渲染该序列，overview 不承载它）;
#   B 已上线   = deploy_fail_state.json 的 last_success_at 不早于 overview.json 与
#                a-stock-all.json 的最大 mtime。
# 逃生: LHB_DEPLOY_GUARD_DISABLE=1 强制走原逻辑（手工补部署等场景）。
RUN_DEPLOY=1
if [ "${LHB_DEPLOY_GUARD_DISABLE:-}" = "1" ]; then
  echo "ℹ LHB_DEPLOY_GUARD_DISABLE=1: 跳过兜底防重复部署判断, 按原逻辑 deploy" | tee -a "$LOG"
else
  "$PY" "$REPO/scripts/check_lhb_rzhb_deploy_needed.py" --chain lhb \
    --data-dir "$REPO/static-site/data" \
    --state-file "$REPO/data/deploy_fail_state.json" 2>&1 | tee -a "$LOG"
  GUARD_RC=${PIPESTATUS[0]}
  if [ "$GUARD_RC" -eq 0 ]; then
    echo "→ 兜底轮无新增可发布龙虎榜数据（与已上线产物一致且已成功部署）, 跳过重复 deploy（避免并发写竞态）" | tee -a "$LOG"
    RUN_DEPLOY=0
  else
    echo "→ 龙虎榜产物有变化/未确认已上线（判定退出码=${GUARD_RC}）, 按原规则推送 deploy ..." | tee -a "$LOG"
  fi
fi

# #149 方案①(2026-10-02): 外层 deploy 锁去掉, deploy.sh 段1 锁外可并发, 段2 git 内部锁串行
DEPLOY_RC=0
if [ "$RUN_DEPLOY" -eq 1 ]; then
  echo "-> 推送 deploy lhb（export+R2 锁外并发, git 段内部锁串行）..." | tee -a "$LOG"
  bash "$REPO/scripts/deploy.sh" lhb 2>&1 | tee -a "$LOG"
  DEPLOY_RC=${PIPESTATUS[0]}
  [ "$DEPLOY_RC" -ne 0 ] && echo "✗ deploy 失败 (rc=$DEPLOY_RC)" | tee -a "$LOG"
fi

echo "=== lhb_backfill.sh 结束 $(date '+%Y-%m-%d %H:%M:%S') deploy=$DEPLOY_RC ===" | tee -a "$LOG"

# 刷新 schedule_stats.json（2026-07-24 方案A根治：从 deploy.sh:72 移到此处，在"结束"行后调用，
# gen_stats 能读到完整"开始+结束"对，正确配对当前任务 exit/dur，不再 pending null）
"$PY" "$REPO/scripts/gen_schedule_stats.py" 2>&1 | tee -a "$LOG" \
  || echo "⚠ gen_schedule_stats.py 失败(退出码 $?)，不阻塞" | tee -a "$LOG"

# 独立 push schedule_stats.json 到 main（2026-07-30 方案C+R2：gen_stats 后立即 push 绕过 deploy.sh 时序）
bash "$REPO/scripts/push_schedule_stats.sh" || echo "⚠ push_schedule_stats 失败" | tee -a "$LOG"

exit "$DEPLOY_RC"
