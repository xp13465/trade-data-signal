#!/bin/bash
# push_schedule_stats.sh - 独立推送 schedule_stats.json 到 main（绕过 deploy.sh 时序矛盾）
#
# 根因（2026-07-30 方案C+R2 根治）：
#   deploy.sh L216 for 循环 git add schedule_stats.json 时，gen_schedule_stats.py
#   尚未运行（7 任务脚本在 gen_stats 之前 push / intraday_snapshot push 块在 gen_stats
#   之前），致 push 的 schedule_stats.json 是上一轮旧版 -> 前端"执行统计"滞后一轮。
#   原"方案A 移到结尾调 gen_stats"只解决了 gen_stats 时序，但 push 仍依赖 deploy.sh
#   下一轮才带最新版 -> 滞后 1 轮（intraday 10min / backfill 次日）。
#
# 方案C+R2：gen_stats 后立即独立 push schedule_stats.json，绕过 deploy.sh 时序。
#   - 7 任务脚本（us_stock/rzhb/futures/lhb/etf/update_all/update_lab）结尾 gen_stats 后调本脚本
#   - intraday_snapshot.sh 选项2：gen_stats 后调本脚本（实时性最佳，当轮 schedule_stats 当轮上线）
#   - deploy.sh L216 移除 schedule_stats（不再由 deploy.sh push，避免和本脚本双写撞 git lock）
#   - backfill_metrics.sh 收尾也调本脚本（2026-12-28 补挂：backfill 16:35/21:00/02:00 槽写完
#     schedule_stats 后此前无人推 R2 → verify-r2 连续脱节告警每晚循环, 调研
#     docs/ops/alert-triage-20261228.md 条2「收尾统一推」根治）
#   - 2026-12-28 加 --skip-if-same：上传前 HEAD 比 ETag，R2 已是相同字节则跳过 PUT+purge
#     （幂等，防「写 schedule_stats 的链比推它的链多」错配下的盲推）
#
# 机制（阶段3：R2 上传，替代 git push worktree + deploy.lock + rebase 兜底）：
#   - gen_stats 刷新本地 schedule_stats.json，upload-data-files 上传到 R2 + purge_cache
#   - 无需 worktree/git push（前端走 R2，static-site/data/ 仍 tracked 作兜底）
#   - R2 上传失败 notify.py --severe 告警（让 schedule_monitor 48h 监控发现）
#
# 用法：bash scripts/push_schedule_stats.sh
# 日志：data/logs/push_schedule_stats_YYYYMMDD_HHMM.log
# 退出码：0 = push 成功 / 无变更跳过；非 0 = push 失败（gen_stats 失败不在此脚本职责，
#         源文件缺失直接 exit 1 不 push 旧版）
set -uo pipefail
# 防脚本运行期间 mac 休眠（caffeinate 跟随脚本 PID，退出自动结束）
if [ "$(uname -s)" = "Darwin" ]; then
    caffeinate -i -w $$ >/dev/null 2>&1 &
fi

source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/lib/repo_paths.sh" || { echo "FATAL: repo_paths.sh missing" >&2; exit 2; }
resolve_repo "${BASH_SOURCE[0]}"
export REPO GIT_REPO   # #75 显式导出,确保 upload_r2.py 子进程继承 REPO(防缺省回退读 trade 旧库)
PY="$REPO/.venv/bin/python"
LOGDIR="$REPO/data/logs"
STAMP=$(date +%Y%m%d_%H%M)
LOG="$LOGDIR/push_schedule_stats_${STAMP}.log"
export LOG   # 让子 bash -c (commit+push 段) 继承 LOG，tee -a 可用

mkdir -p "$LOGDIR"
cd "$REPO"

echo "=== push_schedule_stats.sh 开始 $(date '+%Y-%m-%d %H:%M:%S') ===" | tee "$LOG"
echo "REPO=$REPO GIT_REPO=$GIT_REPO" | tee -a "$LOG"

# 源文件校验：gen_schedule_stats.py 未运行或失败致 schedule_stats.json 缺失 -> 不 push 旧版
SRC="$REPO/static-site/data/schedule_stats.json"
if [ ! -f "$SRC" ]; then
  echo "✗ 源文件不存在：${SRC}（gen_schedule_stats.py 未运行？），跳过 push" | tee -a "$LOG" >&2
  exit 1
fi
# 源文件大小+mtime 用 python3 os.stat 跨平台取值(2026-09-15 用户拍板系统自适应)。
# 根因:原 stat -f '%z'/'%Sm' 是 macOS BSD 格式,Linux GNU stat 不认,云上每跑报
#   "stat: cannot read file system information for '%z'/'%Sm'"。os.stat 单一实现,
#   Darwin/Linux/任意服务器行为一致,迁回 mac 不反着错。mtime 格式对齐本脚本 date 时间戳。
SRC_INFO=$("$PY" -c 'import os, sys, datetime; p = sys.argv[1]; st = os.stat(p); mt = datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"); print(f"{st.st_size} bytes, mtime {mt}")' "$SRC")
echo "源文件：$SRC ($SRC_INFO)" | tee -a "$LOG"

# 上传 schedule_stats.json 到 R2（阶段3：替代 git push，前端走 R2）
# gen_stats 已刷新本地 schedule_stats.json，upload-data-files 上传到 R2 + purge_cache。
# R2 上传失败发告警邮件（notify.py --severe），让 schedule_monitor 发现。
# --skip-if-locked(2026-09-24 P2-4, r2-false-success-rootfix): schedule_stats 低频可迟报,
# 兜底口径订正(2026-12-06, 调研 Q1 文档漂移): A 方案 B0-1(2026-10-23, commit 884f1cc4a)后
# schedule_stats.json 是独立链台账 key(data/.r2_standalone_keys.json), deploy 17:50
# upload-all-data 会结构性跳过台账内 key, 旧「deploy 兜底」注释已失效; 实际兜底 =
# async 收尾 verify-r2 对账补传(云上 12-04~12-06 每趟观测均成功补传, 见
# docs/ops/r2-etf-upload-design-20261206.md Q1)。撞 deploy 全量持锁窗口排队会拉爆调用方 DUR 阈值
# (overfit_monitor.sh:106 → overfit DUR 900s 噪音)。拿不到锁立即跳过, 下次任务 gen_stats 后再传, 不排队。
ALERT_TIME=$(date '+%m-%d %H:%M')
echo "-> 上传 schedule_stats.json 到 R2（upload-data-files + purge, 带 --skip-if-locked）..." | tee -a "$LOG"
# P2-5(2026-09-24 r2skip-alert-fix): upload_r2 --skip-if-locked 撞锁时打印 SKIPPED_LOCKED + exit 0,
# 旧 `if !` 不触发失败分支 → 直接打「✓ schedule_stats.json R2 上传完成」= 假成功标记
# (云上 2026-09-24 21:40:41 日志实证 skip 后仍打 ✓, r2-false-success-rootfix 未收口)。
# 修: 捕获合并输出 + PIPESTATUS[0] 取 upload_r2 真实退出码, 区分「跳过(下轮重试, 非成功)」
# 与「真上传成功」, 假成功标记不再出现。
R2_UPLOAD_OUT=$(env R2_UPLOAD_LOCK_DOMAIN=data R2_UPLOAD_LOCK_TIMEOUT=120 "$PY" "$REPO/scripts/upload_r2.py" --skip-if-locked upload-data-files --skip-if-same schedule_stats.json 2>&1 | tee -a "$LOG")
_R2_UPLOAD_RC=${PIPESTATUS[0]}
if [ "$_R2_UPLOAD_RC" -ne 0 ]; then
  echo "✗ schedule_stats R2 上传失败(rc=${_R2_UPLOAD_RC})，发告警邮件" | tee -a "$LOG"
  "$PY" "$REPO/scripts/notify.py" \
    "[告警] schedule_stats R2上传失败 ${ALERT_TIME}" \
    "push_schedule_stats R2 上传失败，前端"执行统计"将读旧数据，需手动补刷: bash scripts/upload_r2.py upload-data-files schedule_stats.json<br>日志: $LOG" \
    --severe --from-prefix "[告警]" \
    --dedup-key schedule_stats_r2_fail --dedup-window 1800 2>&1 | tee -a "$LOG" || true
  exit 1
fi
if echo "$R2_UPLOAD_OUT" | grep -q "SKIPPED_LOCKED"; then
  # 兜底口径订正(2026-12-07, reviewer §7 建议): 同 L62-68 注释——B0-1 后 upload-all-data
  # 结构性跳过台账 key, 旧「deploy 17:50 兜底」表述已失效; 实际兜底 = verify-r2 每趟台账对账补传。
  echo "⚠ schedule_stats R2 上传锁忙, 本轮跳过(SKIPPED_LOCKED, 下轮重试; 缺口由每趟 verify-r2 台账对账自动补传兜底), 非上传成功" | tee -a "$LOG"
elif echo "$R2_UPLOAD_OUT" | grep -q "SKIPPED_SAME"; then
  # 2026-12-28 调研(docs/ops/alert-triage-20261228.md 条2)根治配套: --skip-if-same 逐文件
  # HEAD 比 ETag, R2 已是相同字节则跳过 PUT+purge ⇒ R2 与本地一致 = 本轮推送目标已达成,
  # 与「真上传成功」同语义处理(补 [恢复] 收口此前失败事件; verify-r2 连续脱节计数随之归零)。
  echo "✓ schedule_stats.json 与 R2 一致, 跳过上传(SKIPPED_SAME, 幂等省一次盲推)" | tee -a "$LOG"
  "$PY" "$REPO/scripts/notify.py" --recover-key schedule_stats_r2_fail \
    "[恢复] schedule_stats_r2_fail 已恢复" \
    "schedule_stats.json 与 R2 内容一致(本轮 SKIPPED_SAME), R2 已是最新, 此前上传失败事件已恢复。" \
    --from-prefix "[恢复]" >> "$LOG" 2>&1 || true
else
  echo "✓ schedule_stats.json R2 上传完成" | tee -a "$LOG"
  # 2026-11-30 体检 P1-3: 真上传成功(非锁跳过) ⇒ 补一条 [恢复] 并入当日摘要。
  "$PY" "$REPO/scripts/notify.py" --recover-key schedule_stats_r2_fail \
    "[恢复] schedule_stats_r2_fail 已恢复" \
    "schedule_stats.json R2 上传本轮成功, 此前上传失败事件已恢复。" \
    --from-prefix "[恢复]" >> "$LOG" 2>&1 || true
fi

echo "=== push_schedule_stats.sh 结束 $(date '+%Y-%m-%d %H:%M:%S') 退出码=0 ===" | tee -a "$LOG"
exit 0
