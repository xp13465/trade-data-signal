#!/usr/bin/env bash
# simtrade_export_publish.sh - 22:55 导出模拟交易账本, 只发布 simtrade.json 一个文件到 R2。
#
# 链路: data/sim_trade.db -> scripts/export_sim_trade.py -> static-site/data/simtrade.json
#       -> upload_r2.py upload-data-files simtrade.json(data/ 前缀, 带 purge)
# 不跑全量 export/deploy: 只动 simtrade.json 一个 key, 不碰其他产物, 不推 main。
#
# 云上由 trade-simtrade-export.timer 调用(22:55, 在 settle 22:50 之后)。
# 手动重跑(无需 env;REPO/GIT_REPO 由 lib 按 $0 双布局推导,env 显式给出时优先):
#   bash scripts/simtrade_export_publish.sh
set -u

# #384 批3(2026-11-29):不再写死 /home 默认。REPO/GIT_REPO 由共享 lib 单点解析
# (env 优先 → $0 双布局推导 → fail-loud),云上与 mac 都能自愈;见 scripts/lib/repo_paths.sh。
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/lib/repo_paths.sh" \
  || { echo "FATAL: scripts/lib/repo_paths.sh missing" >&2; exit 2; }
resolve_repo "${BASH_SOURCE[0]}"
CODE="$GIT_REPO"
PY=${PY:-/usr/bin/python3}
DATA="$REPO/static-site/data"
LOG="$REPO/data/logs/simtrade_export.log"
mkdir -p "$(dirname "$LOG")" "$DATA"

# 2026-12-24 P0-5c 方案A(审查残留根治): 导出先写 staging 文件 —— 闸门都过才原子 mv 到正式
# simtrade.json。为什么: 旧实现 export 直接覆盖正式文件, 闸门 FAIL 时本地已是被挡的新版;
# 尽管 R2 不上传, staticdata_backup_async.sh 的全量 rsync(static-site/data → 公开 staticdata
# 仓)约 T+1 会把这个「被挡半成品」备份进公开数据仓, 与活站 R2 的可信版不一致(§22)。
# staging 放 $REPO/data/(不是 static-site/data): 不被 staticdata rsync 抓走, 也不会被
# data/*.db 的 DB rsync 匹配; 同仓内 mv 是同一文件系统的原子 rename。
STAGING="$REPO/data/.simtrade.json.staging"
mkdir -p "$REPO/data"
_cleanup_staging() { rm -f "$STAGING"; }
trap _cleanup_staging EXIT

echo "[$(date '+%F %T')] simtrade export start" >> "$LOG"
# export 退出码: 0 = ok/missing/empty(正常空态); 2 = 账本 error(损坏/读不了)。
# 非零时不上传、直接 exit 1, 由 systemd 记 failed 触发告警; 线上保留上一份可信 JSON。

if ! "$PY" "$CODE/scripts/export_sim_trade.py" \
    --db "$REPO/data/sim_trade.db" \
    --out "$STAGING" \
    --etf-db "$REPO/data/etf_national_team.db" \
    --log-dir "$REPO/data/logs" >> "$LOG" 2>&1; then
  echo "[$(date '+%F %T')] export FAILED (staging 丢弃, 正式 simtrade.json 未变)" >> "$LOG"
  exit 1
fi

# 成交可行性闸门(P0-5c, 2026-12-24; 来源 docs/ops/data-patrol-inventory-20261224.md):
# 已落账成交价必须在「成交依据 bar 区间」内且时点语义自洽(159103 案 0.600 越界即这一类)。
# FAIL ⇒ 丢弃 staging(正式文件保持上一份可信版本, staticdata 同步也只会拿到可信版),
# exit 1 → trade-simtrade-export.service failed → schedule_monitor 退出失败通道 critical 告警。
# 历史遗留(WARN: same_source/legacy 形态)不阻断 —— 脚本已区分, 2026-12-05 契约: 历史行保留不重算。
# 放 trigger consistency 之前: 价格可行性不过, 再对一致性没有意义。
if ! "$PY" "$CODE/scripts/check_sim_fill_feasibility.py" \
    --db "$REPO/data/sim_trade.db" --etf-db "$REPO/data/etf_national_team.db" >> "$LOG" 2>&1; then
  echo "[$(date '+%F %T')] fill feasibility FAILED (staging 丢弃, 正式 simtrade.json 未变, 未上传)" >> "$LOG"
  exit 1
fi

# 触发器日志一致性闸门(2026-11-30): DB 权威 ↔ 按日 JSONL 镜像 ↔ 成交双向关联。
# FAIL ⇒ 丢弃 staging(同上, 消除旧实现「正式文件已被新 export 覆盖」的同款半成品),
# 由 systemd 记 failed 告警。
if ! "$PY" "$CODE/scripts/check_sim_trade_trigger_consistency.py" \
    --db "$REPO/data/sim_trade.db" --log-dir "$REPO/data/logs" >> "$LOG" 2>&1; then
  echo "[$(date '+%F %T')] trigger consistency FAILED (staging 丢弃, 正式 simtrade.json 未变, 未上传)" >> "$LOG"
  exit 1
fi

# 双闸门都过: 原子发布 staging → 正式文件(同文件系统 rename; 失败则不发布不升级)
if ! mv -f "$STAGING" "$DATA/simtrade.json"; then
  echo "[$(date '+%F %T')] publish staging FAILED (正式 simtrade.json 未变, 未上传)" >> "$LOG"
  exit 1
fi

if ! env REPO="$REPO" R2_UPLOAD_LOCK_DOMAIN=data R2_UPLOAD_LOCK_TIMEOUT=180 \
    "$PY" "$CODE/scripts/upload_r2.py" upload-data-files simtrade.json >> "$LOG" 2>&1; then
  echo "[$(date '+%F %T')] R2 upload FAILED" >> "$LOG"
  exit 1
fi
echo "[$(date '+%F %T')] done" >> "$LOG"
