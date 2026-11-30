#!/usr/bin/env bash
# fund_nav_upload_async.sh - fund-nav R2 上传异步任务(2026-09-23 P1 主链有界化)
#
# 背景: fund-nav 上传(桶化前 fund_nav/{code}.json, 26458 只 ~578MB)是 update_all 主链最大耗时单点:
#   9-22 一次传 21957 只耗时 6225.8s(1h43m), 占 deploy 段 56%; 9-18 超 7200s 被 kill 后
#   checkpoint 断点续传。2026-09-23 桶化(§9B): 产物 nav_bucket/{xx}.json 256 桶(~2MB/桶),
#   PUT 次数固定 256 上传耗时有界。P1 方案 = 产物生成仍主链(export_fund_nav 照跑), 上传拆出主链异步,
#   主链等待区间不再计入 fund-nav 上传时长(否则 update_lab 19:00 等不到)。
#
# 本脚本即异步上传本体:
#   - 由 update_all.sh 在 export_fund_nav 成功后触发。云上走 systemd transient service
#     (独立 cgroup, update_all 退出不清理); 无 systemd 环境 fallback setsid+nohup。
#   - 失败必须告警(不静默): notify.py --severe + --alert-issue(写 data/alerts/latest.md),
#     沿用现有告警链(update_all/deploy 同款), 让 schedule_monitor 发现。
#   - 幂等: upload_r2.py upload-fund-nav 增量指纹(整文件 md5)+ checkpoint 断点续传,
#     重复跑安全(重复触发由 with_lock.py 进程互斥跳过)。
#
# 日志: $REPO/data/logs/fund_nav_upload_async_YYYYMMDD_HHMMSS.log
# 用法: 由 update_all.sh 自动触发; 也可手动: bash scripts/fund_nav_upload_async.sh
set -u

source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/lib/repo_paths.sh" || { echo "FATAL: repo_paths.sh missing" >&2; exit 2; }
resolve_repo "${BASH_SOURCE[0]}"
PY="$REPO/.venv/bin/python"

# 进程互斥: 同日内重复触发(force 重跑/手动补跑)不并发上传。锁跳过=已有在跑, 那趟会负责
# 完成+告警; 上传幂等+checkpoint, 本次跳过不丢数据。用 with_lock.py(fcntl, mac/linux 通用)。
if [ -z "${FUND_NAV_UPLOAD_LOCKED:-}" ]; then
  exec "$PY" "$REPO/scripts/with_lock.py" --nb /tmp/trade_fund_nav_upload.lock \
    env FUND_NAV_UPLOAD_LOCKED=1 bash "$0" "$@"
fi

LOG="$REPO/data/logs/fund_nav_upload_async_$(date +%Y%m%d_%H%M%S).log"
mkdir -p "$(dirname "$LOG")"
echo "=== fund_nav_upload_async 开始 $(date '+%Y-%m-%d %H:%M:%S') ===" | tee -a "$LOG"
echo "REPO=$REPO GIT_REPO=$GIT_REPO" | tee -a "$LOG"

# B 批(2026-11-14) NAV 发布自动恢复: 注入 journal 可见性字段(业务日期/来源轮次),
# env 未设时 upload_r2 侧字段为 None, 行为不变; 字段落在 SafeWriter journal(不进产物字节)。
BIZ_DATE=$(date +%F)
env R2_UPLOAD_LOCK_DOMAIN=fund_nav R2_UPLOAD_LOCK_TIMEOUT=1800 \
  R2_BUSINESS_DATE="$BIZ_DATE" R2_SOURCE_CHANNEL=fund_nav_upload_async \
  "$PY" "$REPO/scripts/upload_r2.py" upload-fund-nav >> "$LOG" 2>&1
rc=$?
if [ "$rc" -ne 0 ]; then
  echo "✗ upload-fund-nav 异步上传失败 rc=$rc (不静默, 走 notify 告警)" | tee -a "$LOG"
  MM_DD_HM=$(date '+%m-%d %H:%M')
  "$PY" "$REPO/scripts/notify.py" "[告警] fund-nav R2 异步上传失败 ${MM_DD_HM}" \
    "fund_nav 异步上传失败(退出码 $rc)。R2 nav_bucket/ 前缀可能停留旧版, 前端「净值走势」懒加载读 R2 会拿到过期数据。<br>建议手动重试: cd $REPO && python scripts/upload_r2.py upload-fund-nav<br>日志: $LOG" \
    --severe --from-prefix "[告警]" --alert-issue "fund-nav异步上传失败" --alert-log "$LOG" \
    --dedup-key "fund_nav_async_upload_fail" --dedup-window 3600 2>&1 | tee -a "$LOG" || true
fi

# B 批(2026-11-14) journal 自愈步: 主链 rc 判定之后、exit 之前(设计报告 D3)。
# 只读扫描 .r2-protected journal; 存在 unknown 才调用既有 recover-protected(自动模式:
# 幂等/全走锁/每对象重试上限 3/超龄只报不试); preparing 留给下一轮正常上传自愈;
# 积压超期发恰一条可行动事件(dedup 6h)。本步任何失败不阻断主链、不改主链 rc。
"$PY" "$REPO/scripts/nav_journal_selfheal.py" --root "$REPO" >> "$LOG" 2>&1 || \
  echo "⚠ nav journal 自愈步失败(不阻断主链, 不改主链 rc)" | tee -a "$LOG"

if [ "$rc" -ne 0 ]; then
  exit "$rc"
fi
echo "✓ upload-fund-nav 异步上传完成 $(date '+%Y-%m-%d %H:%M:%S')" | tee -a "$LOG"
# 2026-11-30 体检 P1-3: 上传成功 ⇒ 补一条 [恢复] 并入当日摘要(no open 则 noop)。
"$PY" "$REPO/scripts/notify.py" --recover-key fund_nav_async_upload_fail \
  "[恢复] fund_nav_async_upload_fail 已恢复" \
  "fund_nav 异步上传本轮成功, 此前 fund-nav R2 上传失败事件已恢复。" \
  --from-prefix "[恢复]" >> "$LOG" 2>&1 || true

# 可选元数据回读位于异步任务尾部，不增加采集/主链等待，不把上传 rc0 当发布凭证。
# 只 GET 固定公开路径，默认 60s/64MiB；不足可手动对同轮续验，未知不发恢复通知。
if [ "${OPS_DELIVERY_EVIDENCE_ENABLED:-0}" = "1" ] && [ "${OPS_NAV_PUBLIC_READBACK_ENABLED:-0}" = "1" ]; then
  "$PY" "$REPO/scripts/ops_nav_publication.py" verify --root "$REPO" --seconds 60 --max-bytes 67108864 >> "$LOG" 2>&1 || \
    echo "NAV 公开回读未完成，发布状态仍以逐桶凭证为准" | tee -a "$LOG"
fi
exit 0  # 回读仅元数据；原上传成功的业务退出码不变。
