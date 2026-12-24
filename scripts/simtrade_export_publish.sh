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

echo "[$(date '+%F %T')] simtrade export start" >> "$LOG"
# export 退出码: 0 = ok/missing/empty(正常空态); 2 = 账本 error(损坏/读不了)。
# 非零时不上传、直接 exit 1, 由 systemd 记 failed 触发告警; 线上保留上一份可信 JSON。

if ! "$PY" "$CODE/scripts/export_sim_trade.py" \
    --db "$REPO/data/sim_trade.db" \
    --out "$DATA/simtrade.json" \
    --etf-db "$REPO/data/etf_national_team.db" \
    --log-dir "$REPO/data/logs" >> "$LOG" 2>&1; then
  echo "[$(date '+%F %T')] export FAILED" >> "$LOG"
  exit 1
fi

# 成交可行性闸门(P0-5c, 2026-12-24; 来源 docs/ops/data-patrol-inventory-20261224.md):
# 已落账成交价必须在「成交依据 bar 区间」内且时点语义自洽(159103 案 0.600 越界即这一类)。
# FAIL ⇒ 不发 export(R2 保留上一份可信 JSON), exit 1 → trade-simtrade-export.service failed
# → schedule_monitor 退出失败通道 critical 告警。
# 历史遗留(WARN: same_source/legacy 形态)不阻断 —— 脚本已区分, 2026-12-05 契约: 历史行保留不重算。
# 放 trigger consistency 之前: 价格可行性不过, 再对一致性没有意义。
if ! "$PY" "$CODE/scripts/check_sim_fill_feasibility.py" \
    --db "$REPO/data/sim_trade.db" --etf-db "$REPO/data/etf_national_team.db" >> "$LOG" 2>&1; then
  echo "[$(date '+%F %T')] fill feasibility FAILED (simtrade.json 未上传)" >> "$LOG"
  exit 1
fi

# 触发器日志一致性闸门(2026-11-30): DB 权威 ↔ 按日 JSONL 镜像 ↔ 成交双向关联。
# FAIL ⇒ 不上传(R2 保留上一份可信 JSON), 由 systemd 记 failed 告警。
if ! "$PY" "$CODE/scripts/check_sim_trade_trigger_consistency.py" \
    --db "$REPO/data/sim_trade.db" --log-dir "$REPO/data/logs" >> "$LOG" 2>&1; then
  echo "[$(date '+%F %T')] trigger consistency FAILED (simtrade.json 未上传)" >> "$LOG"
  exit 1
fi

if ! env REPO="$REPO" R2_UPLOAD_LOCK_DOMAIN=data R2_UPLOAD_LOCK_TIMEOUT=180 \
    "$PY" "$CODE/scripts/upload_r2.py" upload-data-files simtrade.json >> "$LOG" 2>&1; then
  echo "[$(date '+%F %T')] R2 upload FAILED" >> "$LOG"
  exit 1
fi
echo "[$(date '+%F %T')] done" >> "$LOG"
