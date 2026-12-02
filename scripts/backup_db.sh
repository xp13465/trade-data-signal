#!/usr/bin/env bash
# backup_db.sh - 每日 SQLite 热备 sentiment.db + etf_national_team.db + stock_daily.db + sim_trade.db 到独立路径。
#   stock_daily.db 2026-10-28 补入: 代码仓/staticdata 两份本地 DB 副本停掉后, 它是唯一没有
#   R2 备份的库(只剩主库一份), 盘毁即全失; 故与 etf_national_team 同样进本地热备 + R2 上传链。
#
# 用 Python sqlite3.Connection.backup()（SQLite 在线 backup API）做热备：
#   - 不锁库、不阻塞读写（WAL 模式下也能拿到一致快照）
#   - 比直接 cp 文件安全（cp 可能拷到半写状态）
#
# 备份路径：默认 data/backups/（已 .gitignore，不进 git）。
#   外置盘：BACKUP_DIR=/Volumes/<盘>/trade_backup bash scripts/backup_db.sh
# 保留：默认 RETAIN_DAYS=7 天（2026-10-04 回退，与云上 systemd 注入值一致即云盘预算；
#   R2 异地保留期为 14 天），超出自动删，按文件 mtime。
# 日志：data/logs/backup_db_YYYYMMDD_HHMM.log
#
# 用法：bash scripts/backup_db.sh
#       bash scripts/backup_db.sh --dry-run [--only sim_trade]   # 只打印计划, 零副作用
# 退出码：0=全部成功；1=部分/全部失败（仍继续跑完所有 DB，最后报）。
set -u

source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/lib/repo_paths.sh" || { echo "FATAL: repo_paths.sh missing" >&2; exit 2; }
resolve_repo "${BASH_SOURCE[0]}"
export REPO GIT_REPO   # #75 显式导出,确保 upload_r2.py 子进程继承 REPO(防缺省回退读 trade 旧库)
PY="$REPO/.venv/bin/python"

# --dry-run / --only（2026-12-03 G4 补,验收/排查用）：
#   --dry-run 只打印「哪些库会备份到哪」, 不建目录/不备份/不上传/不清理;
#   --only 仅与 --dry-run 搭配(缩小计划展示范围); 生产链没有「只备份一部分」的语义
#   (R2 上传与恢复演练都是全量契约), 故 --only 不带 --dry-run 直接拒绝, 防半链误用。
DRY_RUN=0
ONLY=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --only) ONLY="${2:-}"; [ -n "$ONLY" ] || { echo "FATAL: --only 需要库名(sentiment/etf_national_team/stock_daily/sim_trade)" >&2; exit 2; }; shift ;;
    -h|--help) sed -n '1,12p' "$0"; exit 0 ;;
    *) echo "FATAL: 未知参数 $1(支持 --dry-run / --only <name>)" >&2; exit 2 ;;
  esac
  shift
done
if [ -n "$ONLY" ] && [ "$DRY_RUN" != "1" ]; then
  echo "FATAL: --only 只用于 --dry-run 计划预览; 生产备份/上传/演练必须全量" >&2
  exit 2
fi
wanted() { [ -z "$ONLY" ] || [ "$ONLY" = "$1" ]; }
DB_PAIRS="sentiment:sentiment.db etf_national_team:etf_national_team.db stock_daily:stock_daily.db sim_trade:sim_trade.db"
DBDIR="$REPO/data"
BACKUP_DIR="${BACKUP_DIR:-$DBDIR/backups}"
RETAIN_DAYS="${RETAIN_DAYS:-7}"
STAMP=$(date +%Y%m%d_%H%M)

# --dry-run 计划预览：在任何 mkdir/日志/备份/上传/清理之前退出(零副作用)。
if [ "$DRY_RUN" = "1" ]; then
  echo "=== backup_db.sh --dry-run(仅计划; 不写盘/不上传/不清理) ==="
  echo "REPO=$REPO BACKUP_DIR=$BACKUP_DIR RETAIN_DAYS=$RETAIN_DAYS ONLY=${ONLY:-<全部>}"
  for pair in $DB_PAIRS; do
    name=${pair%%:*}; f=${pair#*:}
    wanted "$name" || continue
    if [ -f "$DBDIR/$f" ]; then
      echo "PLAN backup $name <- $DBDIR/$f -> ${BACKUP_DIR}/${name}_${STAMP}.db"
    else
      echo "PLAN skip   $name <- $DBDIR/$f (源库不存在)"
    fi
  done
  echo "PLAN (生产全量链另含: R2 upload-db 日/周/月三层 + verify_backup 恢复演练)"
  exit 0
fi

LOGDIR="$REPO/data/logs"
LOG="$LOGDIR/backup_db_${STAMP}.log"

# #44 日志不可写隐患根治(同 s06_snapshot 先例): 日志目录/文件不可写时(磁盘满/权限),
# 非交互 bash 里 `2>>"$LOG"` 重定向失败会让 notify.py 告警命令根本不执行 → 告警静默跳过。
# 落到 /tmp fallback, 警告打到 stderr。BACKUP_DIR 不可写另行暴露(备份失败自然告警)。
if ! mkdir -p "$LOGDIR" 2>/dev/null || [ ! -w "$LOGDIR" ] || ! ( : >> "$LOG" ) 2>/dev/null; then
  LOG="/tmp/backup_db_${STAMP}.log"
  echo "$(date '+%F %T') [backup_db] 警告: 日志 $LOGDIR/backup_db_${STAMP}.log 不可写(磁盘满/权限), 改落 fallback $LOG" >&2
fi
mkdir -p "$BACKUP_DIR"

echo "=== backup_db.sh 开始 $(date '+%Y-%m-%d %H:%M:%S') ===" | tee "$LOG"
echo "BACKUP_DIR=$BACKUP_DIR RETAIN_DAYS=$RETAIN_DAYS" | tee -a "$LOG"

# 备份单个 DB：$1=源 db 路径 $2=备份名（不含扩展）
backup_one() {
  local src="$1" name="$2"
  if [ ! -f "$src" ]; then
    echo "⚠ $src 不存在，跳过" | tee -a "$LOG"
    return 0
  fi
  local out="$BACKUP_DIR/${name}_${STAMP}.db"
  local src_sz
  src_sz=$(stat -f%z "$src" 2>/dev/null || stat -c%s "$src" 2>/dev/null)
  echo "-> .backup $src ($src_sz bytes) -> $out" | tee -a "$LOG"
  if "$PY" - "$src" "$out" 2>>"$LOG" <<'PYEOF'
import sqlite3, sys
src_path, dst_path = sys.argv[1], sys.argv[2]
src = sqlite3.connect(src_path)
dst = sqlite3.connect(dst_path)
try:
    src.backup(dst)           # 在线热备，一致快照
finally:
    dst.close()
    src.close()
PYEOF
  then
    local out_sz
    out_sz=$(stat -f%z "$out" 2>/dev/null || stat -c%s "$out" 2>/dev/null)
    echo "✓ $name 备份完成 ($out_sz bytes)" | tee -a "$LOG"
    return 0
  else
    echo "✗ $name 备份失败" | tee -a "$LOG"
    rm -f "$out" 2>/dev/null
    FAILED_DBS="${FAILED_DBS:-} $name"
    return 1
  fi
}

RC=0
FAILED_DBS=""
backup_one "$DBDIR/sentiment.db"        sentiment       || RC=1
backup_one "$DBDIR/etf_national_team.db" etf_national_team || RC=1
backup_one "$DBDIR/stock_daily.db"       stock_daily      || RC=1   # 2026-10-28 补入(唯一无 R2 备份的库)
# 2026-12-03 G4 补入: 模拟交易账本(信号/成交/审计事件), 盘毁即历史不可恢复;
# 与其它库同机制(本地热备 + upload-db 日/周/月三层 R2 归档 + 恢复演练 leg)。
backup_one "$DBDIR/sim_trade.db"         sim_trade        || RC=1

# C4 opt-in sidecar export only. This is a separate matched local set, NOT the
# upload-db objects below. No new R2 channel; missing archive proof stays unknown.
# Metadata/capture failure must not change the established local backup RC or
# notification contract. Policy is explicit; never discover credential/config files.
if [ "${OPS_DELIVERY_EVIDENCE_ENABLED:-0}" = "1" ]; then
  "$PY" "$GIT_REPO/ops/monitoring/benefit_capture.py" \
    --data-root "$REPO" --export-root "$BACKUP_DIR/capture-sets" >> "$LOG" 2>&1 \
    || echo "⚠ C4 capture/evidence failure (原备份退出码不变；成套覆盖未获证明)" | tee -a "$LOG"
fi

# 保留策略：删 RETAIN_DAYS 天前的 *_*.db 备份（按 mtime）
echo "-> 清理 ${RETAIN_DAYS} 天前的备份 ..." | tee -a "$LOG"
find "$BACKUP_DIR" -maxdepth 1 -name '*_*.db' -mtime "+${RETAIN_DAYS}" -print -delete 2>>"$LOG" \
  | tee -a "$LOG" | sed 's/^/  删除 /'

# 汇总当前备份数
N=$(find "$BACKUP_DIR" -maxdepth 1 -name '*_*.db' 2>/dev/null | wc -l | tr -d ' ')
echo "当前备份数：${N}（${BACKUP_DIR}）" | tee -a "$LOG"

# R2 异地备份（异地防盘毁：本地盘毁则 DB 与本地备份同失，R2 是底线）。
# 失败不影响本地备份退出码（RC 保持本地备份结果），但独立发 notify --severe 告警
# (#313, 2026-11-01：对照 verify_backup 内部告警, upload-db 失败不再静默只 echo)。
# BACKUP_NOTIFY_DRY_RUN=1 时 --dry-run(验证用,不真发邮件, L48 打桩纪律)。
# Per-run selector is unrelated to the earlier local hot backups.
BACKUP_RUN_ID=$("$PY" -c 'import uuid; print(uuid.uuid4().hex)')
BACKUP_SOURCE_PROOF="$LOGDIR/r2-db-source-${BACKUP_RUN_ID}.json"
BACKUP_STATE_PROOF="$LOGDIR/r2-state-source-${BACKUP_RUN_ID}.json"
# Keep the existing weekly/explicit drill schedule in the caller. No new job.
REQUIRE_PUBLIC_FUND_SOURCE=0
if [ "${VERIFY_BACKUP_SKIP:-0}" != "1" ]; then
  case "${VERIFY_PUBLIC_FUND:-auto}" in
    0) ;;
    1) REQUIRE_PUBLIC_FUND_SOURCE=1 ;;
    *) [ "$(date +%u)" = "7" ] && REQUIRE_PUBLIC_FUND_SOURCE=1 ;;
  esac
fi
R2_RC=0

# 「完整可恢复集合」成套捕获(备份工作包二, 2026-11-14; 默认关, 主控部署时 STATE_CAPTURE_ENABLED=1 启用)。
# ①捕获: backup_state_capture.py 在三库热备之后读 sidecar 状态集(冻结表/游标/通知/发布/proof
#   台账, 恢复清单=脚本 DECLARED_INVENTORY 捕获前声明), 缺项如实记 missing 不缩小清单;
#   sidecar 捕获期间被修改 ⇒ 整体重试一次, 仍变 ⇒ 记 inconsistent 拒绝宣称完整。
# ②归档: upload_r2.py upload-state-capture 打包推 R2 backup/state_*.tar.gz(私有桶,
#   proof 契约同 upload-db; 上传成功前本地集合不删; 复用 backup_db 锁域=同写 backup/ 前缀)。
# 捕获/上传失败不改本脚本既有 RC 与通知契约(同上方 C4 块), manifest 如实记失败不冒充成功;
# 本段不发任何通知。预算: 捕获+hash+tar+上传实测秒级(见 docs/backup-restore.md), 远小于
# trade-backup-db.service TimeoutStartSec=12600 的看门狗预算。
if [ "${STATE_CAPTURE_ENABLED:-0}" = "1" ] && [ -f "$REPO/scripts/backup_state_capture.py" ]; then
  echo "-> 状态集成套捕获(backup_state_capture.py) ..." | tee -a "$LOG"
  STATE_READY_FILE="$LOGDIR/.state-capture-ready"
  rm -f "$STATE_READY_FILE"
  # F1: 独立出根 state-capture-sets(C4 benefit_capture 的 capture-sets 只认纯 UUID 目录,
  #     同根会让 C4 capture_admission 每晚 CaptureError); F3: --prune-days 参数化本地清理,
  #     只删「已上传且超期」的本任务集合(上传成功前不删)。
  "$PY" "$REPO/scripts/backup_state_capture.py" \
    --repo "$REPO" --backup-dir "$BACKUP_DIR" --stamp "$STAMP" \
    --out-root "$BACKUP_DIR/state-capture-sets" --prune-days "$RETAIN_DAYS" \
    --ready-file "$STATE_READY_FILE" >> "$LOG" 2>&1
  CAPTURE_RC=$?
  echo "状态集捕获 rc=$CAPTURE_RC (0=产出可上传集合, missing 如实记录)" | tee -a "$LOG"
  if [ -s "$STATE_READY_FILE" ]; then
    CAPTURE_SET_DIR=$(cat "$STATE_READY_FILE")
    echo "  集合目录: $CAPTURE_SET_DIR" | tee -a "$LOG"
    if [ -f "$REPO/scripts/upload_r2.py" ]; then
      echo "-> 状态集 R2 归档上传(upload-state-capture) ..." | tee -a "$LOG"
      env R2_STATE_CAPTURE_PROOF="$BACKUP_STATE_PROOF" \
        R2_STATE_CAPTURE_RUN_ID="$BACKUP_RUN_ID" \
        R2_UPLOAD_LOCK_DOMAIN=backup_db R2_UPLOAD_LOCK_TIMEOUT=9000 \
        "$PY" "$REPO/scripts/upload_r2.py" upload-state-capture "$CAPTURE_SET_DIR" >> "$LOG" 2>&1 \
        || echo "⚠ 状态集 R2 上传失败(原备份退出码不变; 本地集合保留)" | tee -a "$LOG"
    fi
  else
    echo "⚠ 状态集捕获失败/不一致, 未产出可上传集合(原备份退出码不变; 详见上方日志)" | tee -a "$LOG"
  fi
  rm -f "$STATE_READY_FILE"
fi

if [ -f "$REPO/scripts/upload_r2.py" ]; then
  echo "-> 推 R2 异地备份 ..." | tee -a "$LOG"
  env R2_DB_BACKUP_REQUIRE_PUBLIC_FUND="$REQUIRE_PUBLIC_FUND_SOURCE" R2_DB_BACKUP_RUN_ID="$BACKUP_RUN_ID" R2_DB_BACKUP_PROOF="$BACKUP_SOURCE_PROOF" R2_UPLOAD_LOCK_DOMAIN=backup_db R2_UPLOAD_LOCK_TIMEOUT=9000 "$PY" "$REPO/scripts/upload_r2.py" upload-db >> "$LOG" 2>&1 || R2_RC=$?
  if [ "$R2_RC" -ne 0 ]; then
    # 2026-11-28: 不再单独发 severe; 与 verify/local 合并成一条(见文件末尾统一告警)。
    echo "⚠ R2 上传失败/降级(不影响本地备份) rc=$R2_RC (合并到本轮统一告警)" | tee -a "$LOG"
  fi
else
  echo "⚠ $REPO/scripts/upload_r2.py 不存在，跳过 R2 异地备份" | tee -a "$LOG"
fi

# 备用机同步清单生产者(G3/G4, 2026-11-15; 默认关, 主控部署时 STANDBY_MANIFEST_ENABLED=1 启用)。
# 把「本轮已上传的 DB 最新版 + 状态集 tar.gz」映射成 standby_sync.py 契约的
# standby/manifest_latest.json(备用机同步唯一入口; 此前该 key 不存在 ⇒ 备用机首次同步 404)。
# 落在既有上传链里(upload-db 之后, 两份 receipt 均已落盘), 不新开进程/定时任务。
# 前置不全(未开启 / 无捕获集合 / 本轮 receipt 缺失)直接跳过; 生成/发布失败只告警不改
# 本脚本 RC(同上方 C4 块的契约), 生成器保证失败不覆盖旧可用 manifest。
if [ "${STANDBY_MANIFEST_ENABLED:-0}" = "1" ]; then
  if [ -n "${CAPTURE_SET_DIR:-}" ] && [ -s "$BACKUP_SOURCE_PROOF" ] && [ -s "$BACKUP_STATE_PROOF" ]; then
    echo "-> 备用机同步清单(upload_r2.py standby-manifest) ..." | tee -a "$LOG"
    env STANDBY_MANIFEST_ENABLED=1 R2_UPLOAD_LOCK_DOMAIN=backup_db R2_UPLOAD_LOCK_TIMEOUT=9000 \
      "$PY" "$REPO/scripts/upload_r2.py" standby-manifest \
      "$CAPTURE_SET_DIR" "$BACKUP_SOURCE_PROOF" "$BACKUP_STATE_PROOF" >> "$LOG" 2>&1 \
      || echo "⚠ 备用机同步清单未更新(原备份退出码不变; 旧 manifest 保留)" | tee -a "$LOG"
  else
    echo "⚠ 备用机同步清单跳过(缺捕获集合或本轮 receipt; 原备份退出码不变)" | tee -a "$LOG"
  fi
fi

# R2 备份恢复演练（verify_backup.sh）：上传 R2 后立即校验可恢复性。
# 只读零风险（下载到临时目录 + integrity_check + 行数对比，不动真实 data/*.db），
# 失败软处理不改 RC（verify 内部自己 notify.py --severe 告警）。
# VERIFY_BACKUP_SKIP=1 可跳过（调试/抢时间时）。2026-07-14 曾丢收盘快照，
# verify 确保 R2 备份真能恢复，消除"备份不可用"隐患。
VERIFY_RC=0
if [ "${VERIFY_BACKUP_SKIP:-0}" != "1" ] && [ -f "$REPO/scripts/verify_backup.sh" ]; then
  echo "-> R2 备份恢复演练(verify_backup.sh) ..." | tee -a "$LOG"
  # 2026-11-28: verify 的告警统一由本脚本合并发送(receipt.complete=false 不再各发一条);
  # 单独跑 verify 时该变量缺省=0, 保持原有独立告警行为不变。
  env VERIFY_BACKUP_RUN_ID="$BACKUP_RUN_ID" VERIFY_BACKUP_SOURCE_PROOF="$BACKUP_SOURCE_PROOF" \
    VERIFY_NOTIFY_SUPPRESS=1 \
    bash "$REPO/scripts/verify_backup.sh" >> "$LOG" 2>&1 || VERIFY_RC=$?
  echo "备份结果 local_rc=$RC upload_rc=$R2_RC verify_rc=$VERIFY_RC run=$BACKUP_RUN_ID" | tee -a "$LOG"
else
  echo "跳过 verify_backup(VERIFY_BACKUP_SKIP=1 或脚本不存在)" | tee -a "$LOG"
fi

echo "=== backup_db.sh 结束 $(date '+%Y-%m-%d %H:%M:%S') 退出码=$RC ===" | tee -a "$LOG"

# ---- 备份链统一告警(2026-11-28 P0,合并同因多条)----
# 每轮最多一条: 本地热备失败 / R2 上传失败(含降级) / verify 恢复演练失败 合并成一条;
# 全部成功 = 零告警; 连续 2 轮失败才升级 severe(状态台账 data/logs/.backup_alert_streak.json)。
# 连败计数按**自然日**去重(2026-11-29 返修 S1): 同一夜手动重跑多次只算 1 轮, 跨夜才 +1。
# 「本地热备成功 + 远端上传失败」= 降级一条, 不再说成「三库全失败」。
# 四元组(登记 docs/ops/alert-checker-registry-20261015.md #22/#23):
#   默认 tier=warning(首轮) / 连续2轮=critical; dedup window=21600s; 聚合域=backup; 首报必达。
# 环境变量 BACKUP_NOTIFY_DRY_RUN=1 时 --dry-run(验证用,不真发邮件, L48)。
DEGRADED_LIST=""
if [ -f "$BACKUP_SOURCE_PROOF" ]; then
  DEGRADED_LIST=$(BACKUP_PROOF="$BACKUP_SOURCE_PROOF" "$PY" - <<'PYEOF' 2>/dev/null || true
import json, os
try:
    d = json.load(open(os.environ["BACKUP_PROOF"]))
except Exception:
    raise SystemExit(0)
items = d.get("degraded") or []
print(",".join(f"{x.get('name', '?')}:{x.get('kind', 'unknown')}"
               for x in items if isinstance(x, dict)))
PYEOF
)
fi
BACKUP_DECISION=""
if [ -f "$REPO/scripts/lib/backup_alert_state.py" ]; then
  BACKUP_DECISION=$("$PY" "$REPO/scripts/lib/backup_alert_state.py" \
    --state "$LOGDIR/.backup_alert_streak.json" \
    --local-rc "$RC" --upload-rc "$R2_RC" --verify-rc "$VERIFY_RC" \
    --degraded "$DEGRADED_LIST" 2>>"$LOG") || BACKUP_DECISION=""
fi
eval "$BACKUP_DECISION"
# 状态机缺失/异常时不得静默: 任一环节失败退化为 severe 直报(E31: 「没报错」不等于真没问题;
# 与正常路径共用同一 dedup key/window, 不会刷屏)。
if [ -z "$BACKUP_DECISION" ] \
   && { [ "$RC" -ne 0 ] || [ "${R2_RC:-0}" -ne 0 ] || [ "${VERIFY_RC:-0}" -ne 0 ]; }; then
  echo "⚠ 告警状态机不可用(backup_alert_state.py 缺失/异常), 退化为 severe 直报" | tee -a "$LOG"
  BACKUP_NOTIFY=1
  BACKUP_SEVERITY=severe
  BACKUP_STREAK=1
  BACKUP_REASONS="alert_state_unavailable"
fi
if [ "${BACKUP_NOTIFY:-0}" = "1" ] && [ -f "$REPO/scripts/notify.py" ]; then
  NOW_STR=$(date '+%Y-%m-%d %H:%M:%S')
  DRY_FLAG=""
  [ "${BACKUP_NOTIFY_DRY_RUN:-0}" = "1" ] && DRY_FLAG="--dry-run"
  SEV_FLAG="--tier warning"
  DEDUP_KEY="backup_chain_failure"
  if [ "${BACKUP_SEVERITY:-warning}" = "severe" ]; then
    SEV_FLAG="--severe"
    # 升级轮用独立 key, 防上一轮 warning 的去重窗把升级吞掉。
    DEDUP_KEY="backup_chain_failure_severe"
  fi
  LOCAL_STATE="本地热备已完成(RC=0)"
  [ "$RC" -ne 0 ] && LOCAL_STATE="本地热备失败(RC=$RC, 失败DB=${FAILED_DBS:-未知})"
  REMOTE_STATE="R2 上传 OK"
  [ "$R2_RC" -ne 0 ] && REMOTE_STATE="R2 上传失败/降级(rc=$R2_RC)"
  VERIFY_STATE="恢复演练 OK"
  [ "${VERIFY_RC:-0}" -ne 0 ] && VERIFY_STATE="恢复演练未通过(rc=$VERIFY_RC, 含本轮 receipt 完整性)"
  VERIFY_LOG=$(ls -t "$LOGDIR"/verify_backup_*.log 2>/dev/null | head -1)
  BODY="备份链本轮异常（连续第 ${BACKUP_STREAK:-1} 轮，${BACKUP_SEVERITY:-warning}）。<br>时间：$NOW_STR<br>${LOCAL_STATE}<br>${REMOTE_STATE}<br>${VERIFY_STATE}"
  [ -n "${DEGRADED_LIST:-}" ] && BODY="$BODY<br>降级明细：${DEGRADED_LIST}（本地热备已成功，仅远端缺失）"
  BODY="$BODY<br>原因：${BACKUP_REASONS:-unknown}<br>日志：$LOG"
  [ -n "${VERIFY_LOG:-}" ] && BODY="$BODY<br>演练日志：$VERIFY_LOG"
  BODY="$BODY<br>请排查：R2 凭据/网络/限流、磁盘空间、DB 锁/损坏；连续 2 轮失败才升级为严重告警。"
  echo "-> 发送备份链统一告警(连续第 ${BACKUP_STREAK:-1} 轮, ${BACKUP_SEVERITY:-warning}) ..." | tee -a "$LOG"
  "$PY" "$REPO/scripts/notify.py" \
    "[告警] 备份链异常 连续${BACKUP_STREAK:-1}轮 $(date '+%m-%d %H:%M')" "$BODY" $SEV_FLAG \
    --from-prefix "[告警]" \
    --alert-issue "backup_db.sh 备份链异常(local_rc=$RC,upload_rc=$R2_RC,verify_rc=${VERIFY_RC:-0},连续${BACKUP_STREAK:-1}轮)" \
    --dedup-key "$DEDUP_KEY" --dedup-window 21600 \
    --alert-log "$LOG" \
    $DRY_FLAG 2>&1 | tee -a "$LOG" || true
else
  echo "备份链本轮无告警(全部成功或已去重 suppress); 连续失败计数=${BACKUP_STREAK:-0}" | tee -a "$LOG"
fi

exit "$RC"
