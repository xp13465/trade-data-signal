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
  exec "$PY" "$REPO/scripts/with_lock.py" --nb "${FUND_NAV_UPLOAD_LOCK:-/tmp/trade_fund_nav_upload.lock}" \
    env FUND_NAV_UPLOAD_LOCKED=1 bash "$0" "$@"
fi

LOG="$REPO/data/logs/fund_nav_upload_async_$(date +%Y%m%d_%H%M%S).log"
mkdir -p "$(dirname "$LOG")"
echo "=== fund_nav_upload_async 开始 $(date '+%Y-%m-%d %H:%M:%S') ===" | tee -a "$LOG"
echo "REPO=$REPO GIT_REPO=$GIT_REPO" | tee -a "$LOG"

# B 批(2026-11-14) NAV 发布自动恢复: 注入 journal 可见性字段(业务日期/来源轮次),
# env 未设时 upload_r2 侧字段为 None, 行为不变; 字段落在 SafeWriter journal(不进产物字节)。
BIZ_DATE=$(date +%F)

# 2026-11-30 批次2(体检 P1-2): 失败自动并轮重试一次 + 失败桶清单落盘次日优先补传。
#   病灶: 11-23/25/26/27 R2 端点间歇性 readback_empty/connection, 每轮 256 桶里偶发 7 个失败,
#   恢复原因多为瞬时网络; 旧逻辑首轮失败即 critical(连续 4 天), 而同日 18:21 下一轮就成功。
#   处置: 同轮失败后等待 FUND_NAV_RETRY_DELAY(默认 90s)重试一次, 且**只重传首轮 FAILED_FILES
#   里的失败桶**(nav_bucket 全为 SafeWriter 受保护对象, checkpoint 会被整体排除, 不能靠它缩小范围;
#   引擎 only_rels 收窄清单, 受保护语义/覆盖前备份逐桶保留); 若日志无 FAILED_FILES(锁/路径类失败)
#   则按正常增量整轮重试;
#   仍失败才告警, 并把 FAILED_FILES 清单落盘 data/alerts/fund_nav_upload_failed.json,
#   下一轮(upload_r2.cmd_upload_fund_nav)读该清单**优先补传**; 全成功后自动清除。
#   测试/演练开关(生产不设): FUND_NAV_UPLOAD_CMD 覆盖上传命令; FUND_NAV_UPLOAD_RETRY=0 关重试;
#   FUND_NAV_RETRY_DELAY 覆盖等待秒; FUND_NAV_NOTIFY_DRY_RUN=1 让 notify 只打印不外发(§18 L48)。
FAILED_LIST="$REPO/data/alerts/fund_nav_upload_failed.json"
mkdir -p "$(dirname "$FAILED_LIST")"
RETRY_DELAY="${FUND_NAV_RETRY_DELAY:-90}"
case "$RETRY_DELAY" in ''|*[!0-9]*) RETRY_DELAY=90 ;; esac
NOTIFY_DRY_ARGS=()
[ "${FUND_NAV_NOTIFY_DRY_RUN:-0}" = "1" ] && NOTIFY_DRY_ARGS=(--dry-run)

run_upload() {  # $1(可选) = 定向重传桶(逗号分隔; 空=正常整轮增量)
  local only="${1:-}"
  if [ -n "${FUND_NAV_UPLOAD_CMD:-}" ]; then
    FUND_NAV_RETRY_ONLY_FILES="$only" bash -c "$FUND_NAV_UPLOAD_CMD" >> "$LOG" 2>&1
  else
    env R2_UPLOAD_LOCK_DOMAIN=fund_nav R2_UPLOAD_LOCK_TIMEOUT=1800 \
      R2_BUSINESS_DATE="$BIZ_DATE" R2_SOURCE_CHANNEL=fund_nav_upload_async \
      FUND_NAV_FAILED_LIST_PATH="$FAILED_LIST" FUND_NAV_RETRY_ONLY_FILES="$only" \
      "$PY" "$REPO/scripts/upload_r2.py" upload-fund-nav >> "$LOG" 2>&1
  fi
}

# P2-1(2026-12-01 审查): FAILED_FILES 只在**当前轮**段落内取。原实现对整个 $LOG tail -1,
# 若首轮有 FAILED_FILES、重试轮失败但无该行(锁/路径类), 会取到首轮清单误判恢复、翻 0
# 掩盖重试轮系统性失败。轮次边界 = 每轮上传前写入的 mark 行(本脚本独占该前缀)。
ROUND_MARK_PREFIX="== FUNDNAV_ROUND "
mark_round() { echo "${ROUND_MARK_PREFIX}$1 ==" >> "$LOG"; }
last_failed_files() {
  awk -v p="$ROUND_MARK_PREFIX" 'index($0, p) == 1 { start = NR } { line[NR] = $0 }
       END { for (i = (start ? start : 1); i <= NR; i++) print line[i] }' "$LOG" 2>/dev/null \
    | grep -o 'FAILED_FILES: .*' | tail -1 | sed 's/^FAILED_FILES: //'
}

write_failed_list() {  # $1 = 退出码; 取本次日志最后一条 FAILED_FILES 落盘(空则 files=[])
  local _rc="$1" _files
  _files="$(last_failed_files)"
  if [ -z "$_files" ] && [ -f "$FAILED_LIST" ]; then
    # 无 FAILED_FILES(锁/路径类失败): 不拿空清单覆盖旧的「次日优先补传」清单(仅影响排序)。
    echo "  (本轮无 FAILED_FILES, 保留既有失败桶清单不做覆盖)" >> "$LOG"
    return 0
  fi
  "$PY" - "$FAILED_LIST" "$_rc" "$_files" >> "$LOG" 2>&1 <<'PYEOF'
import datetime, json, os, sys
path, rc, names = sys.argv[1], int(sys.argv[2]), [s.strip() for s in sys.argv[3].split(",") if s.strip()]
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump({"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
               "rc": rc, "files": names}, f, ensure_ascii=False, indent=2)
    f.write("\n")
os.replace(tmp, path)
PYEOF
  local _pyrc=$?
  if [ "$_pyrc" -ne 0 ]; then
    echo "⚠ fund-nav 失败桶清单落盘失败(不阻断主链)" | tee -a "$LOG"
  fi
}

mark_round first
run_upload
rc=$?
if [ "$rc" -ne 0 ] && [ "${FUND_NAV_UPLOAD_RETRY:-1}" != "0" ]; then
  write_failed_list "$rc"
  RETRY_ONLY="$(last_failed_files)"
  if [ -n "$RETRY_ONLY" ]; then
    echo "↻ upload-fund-nav 首轮失败 rc=$rc, ${RETRY_DELAY}s 后只重传失败桶: $RETRY_ONLY" | tee -a "$LOG"
  else
    echo "↻ upload-fund-nav 首轮失败 rc=$rc 且日志无 FAILED_FILES(如锁/路径类失败), ${RETRY_DELAY}s 后按正常增量重试一次" | tee -a "$LOG"
  fi
  sleep "$RETRY_DELAY"
  mark_round retry
  run_upload "$RETRY_ONLY"
  rc=$?
  if [ "$rc" -eq 0 ]; then
    echo "✓ 并轮重试成功(首轮失败为瞬时故障, 本轮不告警); 失败桶清单已清除" | tee -a "$LOG"
  fi
fi

if [ "$rc" -eq 0 ]; then
  rm -f "$FAILED_LIST"   # 全成功 → 失败桶清单使命结束(覆盖 FUND_NAV_UPLOAD_CMD 演练路径)
fi

# B 批(2026-11-14) journal 自愈步 + 2026-12-01 rc 闭环修复(体检遗留: 数据已恢复但告警不闭环)。
# 位置 = 主链 rc 判定之后、失败告警/exit 之前(设计报告 D3「rc 判定后」不变; 告警前移为闭环让路)。
# 病灶(11-30 23:20 实例): 上传两轮后 11 个桶 FAILED_FILES、rc=1, selfheal 的 recover-protected
#   把这 11 个桶补成 confirmed(state 261/261, reconcile_source=recover-protected), 但主链仍按
#   上传 rc=1 走失败分支 ⇒ 失败告警照发、[恢复] 不发、台账不闭环。
# 现口径: rc!=0 且本轮日志有 FAILED_FILES ⇒ 把清单交给自愈步; 恢复后逐键核对「journal
#   state=confirmed 且 .r2_fund_nav_state.json 记账 md5 == 本地当前文件 md5」(P3-3 回写证据)
#   ⇒ rc 1→0, 跳过失败告警、清失败桶清单, 走成功路径补发既有 [恢复](--recover-key, 同 dedup 键);
#   仍有任一失败桶未确认 ⇒ rc 不变、失败告警照发(禁止无条件 rc=0 / 禁止吞真失败)。
# 本轮无 FAILED_FILES(锁/路径类失败)⇒ 无目标桶可判定, rc 保持原值。自愈步内部失败不阻断主链。
SELFHEAL_ARGS=(--root "$REPO")
SELFHEAL_FAILED_NOW=""
if [ "$rc" -ne 0 ]; then
  SELFHEAL_FAILED_NOW="$(last_failed_files)"
  if [ -n "$SELFHEAL_FAILED_NOW" ]; then
    SELFHEAL_ARGS+=(--ack-files "$SELFHEAL_FAILED_NOW")
  else
    echo "  (本轮无 FAILED_FILES, 自愈步无法按失败桶判定闭环, 主链 rc 保持 ${rc})" | tee -a "$LOG"
  fi
fi
# P2-2(2026-12-01 复审修正): 自愈步内层 recover 工作预算默认 900s(原 600s)。
#   依据(云上 11-30 实测): 11 个失败桶确认跨 23:47:18→23:54:58 = 460s; recover 全量 261 行
#   23:46–23:54 ≈540s, 原 600s 预算刚好贴顶(rc=0 与此吻合)。目标场景恰是降级态
#   (server_500/old_read 重试), 比健康态更慢 ⇒ 600s 不够留余量, 取 900s。
#   注意: 本预算只防自愈步内部挂死, **不覆盖锁等待** —— upload 侧 R2_UPLOAD_LOCK_TIMEOUT
#   =1800s 发生在自愈之前; 失败告警最坏延迟 ≈ 锁等待 1800s + 自愈 900s ≈ 45min。
#   外层 systemd-run 无运行时长上限(simple 型; DefaultTimeoutStartUSec=1min30s 只约束启动相,
#   实测 11-30 selfheal unit 连续跑 2h23m 未被杀) ⇒ 外层 > 内层梯度成立, 无需改云上 unit。
SELFHEAL_BUDGET="${FUND_NAV_SELFHEAL_BUDGET:-900}"
case "$SELFHEAL_BUDGET" in ''|*[!0-9]*) SELFHEAL_BUDGET=900 ;; esac
env R2_UPLOAD_WORK_TIMEOUT="$SELFHEAL_BUDGET" \
  "$PY" "$REPO/scripts/nav_journal_selfheal.py" "${SELFHEAL_ARGS[@]}" >> "$LOG" 2>&1 || \
  echo "⚠ nav journal 自愈步失败(不阻断主链, 不改主链 rc)" | tee -a "$LOG"

if [ "$rc" -ne 0 ]; then
  ACK_JSON="$(grep -o 'NAV_SELFHEAL_ACK: .*' "$LOG" 2>/dev/null | tail -1 | sed 's/^NAV_SELFHEAL_ACK: //')"
  if [ -z "$ACK_JSON" ]; then
    echo "✗ 无自愈 ACK 判定依据(本轮 FAILED_FILES 为空或自愈步内部失败), 主链 rc 保持 ${rc}(失败告警照发)" | tee -a "$LOG"
  elif printf '%s' "$ACK_JSON" \
      | "$PY" -c 'import json,sys; sys.exit(0 if json.load(sys.stdin).get("recovered") else 1)' 2>/dev/null; then
    echo "✓ 自愈 recover 后本轮失败桶已全部 confirmed(原 FAILED_FILES: $SELFHEAL_FAILED_NOW), 主链 rc ${rc}→0; 失败告警不发, 失败桶清单清除" | tee -a "$LOG"
    rc=0
    rm -f "$FAILED_LIST"
  else
    echo "✗ 自愈 recover 后仍有未确认失败桶, 主链 rc 保持 ${rc}(失败告警照发)" | tee -a "$LOG"
  fi
fi

if [ "$rc" -ne 0 ]; then
  write_failed_list "$rc"
  FAILED_NOW="$(last_failed_files)"
  MM_DD_HM=$(date '+%m-%d %H:%M')
  if [ "${FUND_NAV_UPLOAD_RETRY:-1}" = "0" ]; then
    RETRY_NOTE="本轮未并轮重试(FUND_NAV_UPLOAD_RETRY=0)"
  else
    RETRY_NOTE="已并轮重试一次仍失败"
  fi
  "$PY" "$REPO/scripts/notify.py" "[告警] fund-nav R2 异步上传失败 ${MM_DD_HM}" \
    "fund_nav 异步上传失败(退出码 $rc; ${RETRY_NOTE})。R2 nav_bucket/ 前缀可能停留旧版, 前端「净值走势」懒加载读 R2 会拿到过期数据。<br>失败桶: ${FAILED_NOW:-未知(见日志 FAILED_FILES)}<br>失败清单已落盘, 下一轮将优先补传: $FAILED_LIST<br>建议手动重试: cd $REPO && python scripts/upload_r2.py upload-fund-nav<br>日志: $LOG" \
    --severe --from-prefix "[告警]" --alert-issue "fund-nav异步上传失败" --alert-log "$LOG" \
    --dedup-key "fund_nav_async_upload_fail" --dedup-window 3600 \
    ${NOTIFY_DRY_ARGS[@]+"${NOTIFY_DRY_ARGS[@]}"} 2>&1 | tee -a "$LOG" || true
fi

if [ "$rc" -ne 0 ]; then
  exit "$rc"
fi
echo "✓ upload-fund-nav 异步上传完成 $(date '+%Y-%m-%d %H:%M:%S')" | tee -a "$LOG"
# 2026-11-30 体检 P1-3: 上传成功(含自愈 recover 后闭环) ⇒ 补一条 [恢复] 并入当日摘要(no open 则 noop)。
"$PY" "$REPO/scripts/notify.py" --recover-key fund_nav_async_upload_fail \
  "[恢复] fund_nav_async_upload_fail 已恢复" \
  "fund_nav 异步上传本轮成功(含 journal 自愈 recover 闭环), 此前 fund-nav R2 上传失败事件已恢复。" \
  --from-prefix "[恢复]" ${NOTIFY_DRY_ARGS[@]+"${NOTIFY_DRY_ARGS[@]}"} >> "$LOG" 2>&1 || true

# 可选元数据回读位于异步任务尾部，不增加采集/主链等待，不把上传 rc0 当发布凭证。
# 只 GET 固定公开路径，默认 60s/64MiB；不足可手动对同轮续验，未知不发恢复通知。
if [ "${OPS_DELIVERY_EVIDENCE_ENABLED:-0}" = "1" ] && [ "${OPS_NAV_PUBLIC_READBACK_ENABLED:-0}" = "1" ]; then
  "$PY" "$REPO/scripts/ops_nav_publication.py" verify --root "$REPO" --seconds 60 --max-bytes 67108864 >> "$LOG" 2>&1 || \
    echo "NAV 公开回读未完成，发布状态仍以逐桶凭证为准" | tee -a "$LOG"
fi
exit 0  # 回读仅元数据；原上传成功的业务退出码不变。
