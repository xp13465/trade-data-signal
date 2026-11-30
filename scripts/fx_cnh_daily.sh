#!/usr/bin/env bash
# fx_cnh_daily.sh - USD/CNH 已核验日线独立采集(v1.1.22, 2026-11-30)
#
# 作用: 交易日 06:45 起跑, 拉新浪 fx_susdcnh 日线 → 按 as-of 写「今天」的 daily_metric.usdcnh
# (评分日 D 用 bar D-1; 纽约 17:00 收盘随美国夏令时), 失败每 10 分钟重试至 09:00。
# 为什么需要它: 17:50 update_all 的 metrics 步也会写当天行(算分前兜底), 但白天页面/日更链路
# 想在更早就拿到「上一完整日线」; 且独立入口的失败能在调度侧看得见(exit 1 交看门狗)。
# 只在 FX_ACTIVATION_ENABLED 开启时写库(未开启=空转退出 0, 不算失败); 非交易日空转退出 0。
# 云上部署(段二): 建 trade-fx-cnh-daily.service/timer(06:45 Asia/Shanghai)指向本脚本即可;
# 未建 timer 也不影响正确性(17:50 runner 兜底)。
#
# 用法: bash scripts/fx_cnh_daily.sh [--interval 600 --deadline 09:00]
# 日志: data/logs/fx_cnh_daily.log (append)
set -u

source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/lib/repo_paths.sh" || { echo "FATAL: repo_paths.sh missing" >&2; exit 2; }
resolve_repo "${BASH_SOURCE[0]}"
export REPO GIT_REPO
PY="$REPO/.venv/bin/python"
LOGDIR="$REPO/data/logs"
mkdir -p "$LOGDIR"
LOG="$LOGDIR/fx_cnh_daily.log"

cd "$REPO" || exit 2
echo "=== fx_cnh_daily 开始 $(date '+%Y-%m-%d %H:%M:%S') ===" >> "$LOG"
"$PY" -m app.collector.fx_daily "$@" 2>&1 | tee -a "$LOG"
rc=${PIPESTATUS[0]:-1}
echo "=== fx_cnh_daily 结束 rc=$rc $(date '+%Y-%m-%d %H:%M:%S') ===" >> "$LOG"
exit "$rc"