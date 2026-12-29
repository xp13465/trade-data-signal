#!/usr/bin/env bash
# r2_upload_async.sh — 全量 R2 上传异步任务(2026-10-04 P1 主链有界化, 照 fund_nav_upload_async.sh 形态)
#
# 背景: deploy.sh 段1 的 R2 上传 17 条通道逐条串行(看门狗 900~7200s)阻塞主链:
#   10-04 update_all 段1(export+R2+rsync)10007s=2h48m 里 R2 上传占大头; 09-20 更达 10754s≈3h。
#   一次 R2 故障/周日 force_full 全量+verify-r2 ~3 万 key 对账, 能把整条 deploy 链压 2.8h。
#   P1 方案 = 上传拆出主链异步(systemd transient service 独立 cgroup, deploy 退出不清理),
#   主链不再被 R2 阻塞; 数据上线允许延迟 ≤1~2h(下一趟 deploy 的 R2 增量 + verify-r2 对账兜底)。
#
# 本脚本即异步上传本体(deploy.sh 触发; 云上 systemd-run / 本地 nohup fallback):
#   - 通道集合 + 看门狗估算 + 失败处理, 与 deploy.sh 原 R2 段完全一致(本脚本是唯一落点,
#     deploy.sh 不再串行跑 R2, 只触发本脚本)。可回退: R2_ASYNC_UPLOAD=0 时 deploy.sh 同步
#     跑本脚本(等同旧行为阻塞主链)。
#   - 失败必须告警(不静默): 先 verify-channels 轻量对账(2026-09-21 降噪) → 真缺口才 notify
#     --severe(不传 --alert-issue: latest.md 由 L46④ 的 send(severe=True) 自动镜像登记),
#     沿用现有告警链让 schedule_monitor 发现。
#   - 幂等: upload_r2.py 增量指纹(整文件 md5)+ checkpoint 断点续传, 重复跑安全; 并发触发由
#     with_lock --block-timeout 有界等待(防重复 PUT 放大 9 月 Class A 超免费额度事故): 锁在界内
#     释放则继续; 超界才跳过+留痕(r2_upload_skip_notify.sh 写并发跳过标记, 在跑实例收尾增量补跑,
#     消灭「某交易日数据因 async 跳过拖到下一趟 deploy」——2026-10-04 ③ 需求)。
#   - 周日 weekday==6 force_full 全量上传(漂移防护, 刻意设计)保留: 运行日=周日即全量,
#     本脚本不取消、不改为增量, 只改执行方式/时机。
#
# 日志: $REPO/data/logs/r2_upload_async_YYYYMMDD_HHMMSS.log
#   #239-J1(2026-10-17): 等锁可观测性 —— 子进程心跳行(tmp_log)按 ≤1 行/5 分钟镜像进本主日志,
#   每通道收尾落「等锁统计: 最长等锁 Ns」, 收尾 banner 汇总「等锁: 次数=N 最长=Ns」(见 _mirror_lock_heartbeat)。
#   纯可见性加法: 锁语义/sleep/超时/看门狗判据一律未动; 节流可用 env R2_LOCK_BEAT_MIRROR_SECS 覆盖。
# 用法: 由 deploy.sh 自动触发; 也可手动: REPO=... GIT_REPO=... bash scripts/r2_upload_async.sh
set -u
# 不 set -e: 每通道显式判退出码, 失败累积 R2_FAIL 走收尾统一告警(与 deploy.sh 同款)。

source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/lib/repo_paths.sh" || { echo "FATAL: repo_paths.sh missing" >&2; exit 2; }
resolve_repo "${BASH_SOURCE[0]}"
# 看门狗判据纯函数库(2026-10-11 抽取, 见 lib/upload_watchdog.sh 头注): 低速窗口/杀停/收尾豁免
# 三个判定抽成无副作用纯函数, 供本脚本调用 + 测试 static-only source 覆盖(§18 L50)。
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/lib/upload_watchdog.sh" || { echo "FATAL: upload_watchdog.sh missing" >&2; exit 2; }
PY="$REPO/.venv/bin/python"

# 进程互斥: 同日内重复触发(多 pipeline deploy 并发/force 重跑)不并发上传。
# 2026-10-04 ③ 有界等待取代整批跳过(--nb): 锁被占 = 另一 async 在跑, 等它在界内释放则继续
# (幂等增量, 直接传当前本地文件含更新 export); 超界才跳过+留痕(r2_upload_skip_notify.sh 写并发
# 跳过标记), 在跑实例收尾检测到标记增量补跑一次数据通道 —— 既保主链不被阻塞(async 脱离主链),
# 又消灭「某交易日数据因 async 跳过直到下一趟 deploy 才上 R2」(多趟 deploy 落同一 async 窗口时,
# 后到那趟的 export 可能在跑实例已传过的通道后落地 = 真缺口, 非纯去重)。等待有界
# (ASYNC_LOCK_WAIT_SEC 默认 600s), 不无限阻塞。用 with_lock.py(fcntl, mac/linux 通用,
# 同 fund_nav_upload_async); 钩子 r2_upload_skip_notify.sh 在跳过时留痕三处(deploy 日志
# DEPLOY_LOG env + data/logs/r2_upload_async_skip.log + latest.md, 正常降级不轰炸不发 --severe)。
if [ -z "${R2_UPLOAD_ASYNC_LOCKED:-}" ]; then
  "$PY" "$REPO/scripts/r2_pending_context.py" enqueue || {
    echo "✗ async proof registration failed; request metadata retained, no implicit authorization" >&2
    exit 1
  }
  exec "$PY" "$REPO/scripts/with_lock.py" \
    --block-timeout "${ASYNC_LOCK_WAIT_SEC:-600}" \
    --on-timeout "$REPO/scripts/r2_upload_skip_notify.sh" \
    /tmp/trade_r2_upload_async.lock \
    env R2_UPLOAD_ASYNC_LOCKED=1 bash "$0" "$@"
fi

# Retire this invocation's private proof on normal/error exit; skipped outer exec keeps
# its private temp dir for diagnosis (no public pointer, safe fail-closed; tmp cleanup policy applies).
_cleanup_export_proof() {
  "$PY" "$REPO/scripts/r2_pending_context.py" retire-source >/dev/null 2>&1 || true
  # 2026-12-04 返修 F3: 异常退出兜底 —— 通道已落记录但没走到 finalize_verify(SIGTERM/脚本错误)
  # ⇒ 补发一条聚合 critical(同 dedup key), 防记录被随退出静默删掉。SIGKILL 无法捕获, 见文档残余说明。
  if [ "${R2_FINALIZE_DONE:-0}" != "1" ] && [ -n "${R2_CHANNEL_FAIL_RECORD:-}" ] \
     && [ -s "${R2_CHANNEL_FAIL_RECORD}" ]; then
    _fb_report=""
    _fb_report="$("$PY" "$REPO/scripts/upload_r2.py" channel-fail-report "$R2_CHANNEL_FAIL_RECORD" \
      --format html --expect ${R2_FAIL:-} 2>/dev/null || true)"
    "$PY" "$REPO/scripts/notify.py" "[告警] R2上传失败" \
      "r2_upload_async.sh 异常退出(SIGTERM/脚本错误), 未走到收尾对账(finalize_verify)。<br>任务: r2_upload_async.sh(异常退出兜底)<br>${_fb_report:-本轮通道失败记录读取失败(见日志)}<br>已知失败通道:${R2_FAIL:- 无}; 本轮未完成轻量对账, 缺口状态待人工确认<br>处置: 查日志后按正常入口重跑: REPO=... GIT_REPO=... bash scripts/r2_upload_async.sh<br>日志: ${LOG:-未知}" \
      --severe --from-prefix "[告警]" --dedup-key deploy_r2_upload_fail --dedup-window 21600 \
      2>&1 | tee -a "${LOG:-/dev/null}" || true
  fi
  # 本实例自建的通道失败记录文件随退出删除(外部传入的文件不动); 兜底告警已在上面发出。
  if [ "${R2_CHANNEL_FAIL_RECORD_OWNED:-}" = "1" ] && [ -n "${R2_CHANNEL_FAIL_RECORD:-}" ]; then
    rm -f -- "$R2_CHANNEL_FAIL_RECORD" 2>/dev/null || true
  fi
}
trap _cleanup_export_proof EXIT

LOG="$REPO/data/logs/r2_upload_async_$(date +%Y%m%d_%H%M%S).log"
mkdir -p "$(dirname "$LOG")"
echo "=== r2_upload_async 开始 $(date '+%Y-%m-%d %H:%M:%S') ===" | tee -a "$LOG"
echo "REPO=$REPO GIT_REPO=$GIT_REPO" | tee -a "$LOG"

# 被看门狗超时 kill 的通道记录(#177 解静音: verify-channels 收尾对账时对这些通道保留告警,
# 不适用轻量对账静音——该通道本轮从未真正完成上传, 死循环下 R2 可能静默陈旧)。
R2_KILLED=""
# #217③(2026-10-06): 被 kill 通道的「kill 前 tmp_log 尾部 30 行」累积(HTML 片段), 供收尾
# 告警正文引用。旧行为 kill 后直接 rm tmp_log + 主日志只 tail -1 → 10-06 17:16 告警详情
# 「无输出」不可定因。现 kill 前把尾部 30 行落主日志(见 _dump_kill_tail), 并累积到本变量。
R2_KILL_CTX=""

# #239-J1(2026-10-17): 等锁可观测性。止血步(upload_r2.py 排队等锁每 30s 心跳)只把心跳打到
# stderr → 落 tmp_log, 而 tmp_log 成功轮只 `tail -1` 进主日志、随即 rm ⇒ 生产里「没等到锁」
# 与「等到但靠心跳逃生」不可区分(b4a §3 实证: 云上 16 轮日志 grep「等待 R2 上传锁」= 0 命中)。
# 本段只加可见性, 三件事: ①心跳行低频镜像进主日志(默认每 5 分钟一行, 首行即时; 30 分钟级等待
# 约 6 行, 不刷屏) ②每通道收尾落一行「等锁统计: 最长等锁 Ns」 ③收尾 banner 汇总「等锁次数/最长」。
# 不动锁语义 / sleep 间隔 / 超时值 / 看门狗判据(与 #239 止血步同口径)。
R2_LOCK_WAIT_N=0        # 本轮出现等锁(≥30s 心跳留痕)的通道数
R2_LOCK_WAIT_MAX=0      # 本轮最长等锁秒数(30s 粒度: 取该通道最后一个心跳的「已等待 Ns」)
R2_LOCK_WAIT_LAST=0     # 当前通道最近观测到的等锁秒数(每通道开始清零)
_LOCK_BEAT_AT=0         # 上次镜像到主日志时的通道内已 sleep 秒数(节流基准, 无墙钟依赖)
_LOCK_BEAT_LOGGED=0      # 当前通道是否已镜像过(首次即时, 之后按间隔)
# 镜像间隔(秒): 默认 300(5min)。0 = 每个采样点都镜像(排障用, 不推荐常开)。
_LOCK_BEAT_MIRROR_SECS="${R2_LOCK_BEAT_MIRROR_SECS:-300}"
case "$_LOCK_BEAT_MIRROR_SECS" in ''|*[!0-9]*) _LOCK_BEAT_MIRROR_SECS=300 ;; esac

# 加载 .env(PURGE_SECRET 等 Worker 凭证)到环境, 确保手动跑时子进程(upload_r2.py)能读
# PURGE_SECRET 调 /api/purge-cache 清 edge cache(与 deploy.sh 同款, 防手动触发丢凭证致 purge 失败)。
# ⚠ R2_TRADESIM_GZIP(上行 gzip 全体回滚总闸: trade_sim / lab / kelly-parts* 等所有 gzip 通道)
#   也必须放这里/本链环境: 上传通道与
#   verify-r2 是同一条链的两个子进程, 开关必须同时作用于两者; 只改一侧会让 verify 按另一种
#   编码对账整池判不一致并补传回它认为的编码(= 迁移/回滚被悄悄撤销, 见 upload_r2.py 注释)。
set -a
[ -f "$GIT_REPO/.env" ] && . "$GIT_REPO/.env"
[ -f "$REPO/.env" ] && . "$REPO/.env"
set +a

# ---- 看门狗换代(#174, 2026-10-05): 总存活时长判据废弃 -> 停滞判据(主)+ 低速判据(辅)+ 7200s 硬兜底 ----
# ---- 低速判据修复(2026-10-11, upload-trade-sim 两轮误杀): a1 窗口 300s→max(900,HTTP+300) 防梯度倒置
#      + a2 收尾豁免(剩 ≤2 个文件不杀)。判据纯函数抽到 lib/upload_watchdog.sh; 根因见
#      docs/ops/watchdog-tradesim-slowkill-20261011.md ----
# 业界(rclone --timeout / rsync --timeout / curl --speed-limit / systemd WatchdogSec)全按
# 「IO 停滞/无进展」判死, 不按「进程活了多久」—— 健康全量(如 1718 key 备份)只要日志在推进
# 就放行, 不被总时长误杀(根因: _backup_overwritten_keys 串行备份 ~2200s 被显式 900s 误杀 → 死循环)。
# 显式 ch_timeout(900/1800/7200)仅保留参数接口兼容调用点(必须从参数剥离数字, 否则会当子命令
# 传进 upload_r2.py), 不再作 kill 判据。upload_r2.py 打印的 R2_BYTES_TOTAL 估算行不再被消费。
_fmt_mtime() {
  # 文件 mtime 秒值(epoch): Linux stat -c %Y / macOS stat -f %m 兼容。失败回退 0。
  if stat -c %Y "$1" 2>/dev/null; then
    return 0
  fi
  stat -f %m "$1" 2>/dev/null || echo 0
  return 0
}

# #217③: kill 前把 tmp_log 尾部 30 行落进主日志(事后定因材料; 旧行为只 tail -1 且 kill 后
# 立即 rm tmp_log → 事后不可定因)。同时累积到 R2_KILL_CTX(HTML 片段)供收尾告警正文引用。
_dump_kill_tail() {
  local _f="$1" _desc="$2" _tail30 _esc
  # 结构化锁事件只经增量 mirror 持久化；诊断 tail 不重复落同一来源事件。
  # 不按文本去重：不同来源行即使 JSON 相同，也由 mirror 各保留一次。
  _tail30="$(tail -30 "$_f" 2>/dev/null | sed '/^R2_LOCK: /d')"
  echo "  --- [$_desc] kill 前 tmp_log 尾部 30 行(定因材料) ---" | tee -a "$LOG"
  if [ -n "$_tail30" ]; then
    printf '%s\n' "$_tail30" | tee -a "$LOG"
    # 转义 HTML 尖括号 + 逐行接 <br>(告警正文为 HTML)供告警正文
    _esc="$(printf '%s' "$_tail30" | sed 's/</\&lt;/g; s/>/\&gt;/g' | awk '{printf "%s<br>", $0}')"
  else
    echo "  (尾部无业务输出；R2_LOCK 事件由独立镜像保留)" | tee -a "$LOG"
    _esc="（尾部无业务输出）"
  fi
  R2_KILL_CTX="${R2_KILL_CTX}<br><b>[$_desc] kill 前尾部 30 行:</b><br>${_esc}"
}

# #239-J1: 心跳镜像 —— 把 tmp_log 里最新的心跳行(「⏳ 等待 R2 上传锁 Ns(上限 M s...)」)低频
# 抄进主日志。节流基准用「通道内已 sleep 秒数 _slept」(纯计数, 无墙钟/时刻依赖 ⇒ 可注入可测);
# 首次观测即时落, 之后每 _LOCK_BEAT_MIRROR_SECS 秒最多一行(低频, 防 30 分钟等锁刷 60 行)。
# 只读 tmp_log + 写主日志, 不改任何判定/超时/锁行为。
_mirror_lock_heartbeat() {
  local _f="$1" _desc="$2" _slept="$3" _hb _secs
  _hb="$(grep -F '等待 R2 上传锁' "$_f" 2>/dev/null | tail -1)"
  [ -z "$_hb" ] && return 0
  # 取「等待 R2 上传锁 」之后、首个 s 之前的秒数(纯 bash 参数展开, 不用 `grep -o '[0-9]+'`:
  # 那样会把文案里 `R2` 的 "2" 也抠出来 ⇒ _secs 变 "2\n30" 多行脏值, 下游整型比较直接报错。
  # 同款纯 bash 解析先例 = lib/upload_watchdog.sh::r2_parse_progress)。
  _secs="${_hb##*等待 R2 上传锁 }"
  _secs="${_secs%%s*}"
  case "$_secs" in ''|*[!0-9]*) return 0 ;; esac   # 文案漂移/解析不出 ⇒ 静默跳过, 不污染 LAST
  R2_LOCK_WAIT_LAST="$_secs"
  if [ "$_LOCK_BEAT_LOGGED" -eq 0 ] || [ $((_slept - _LOCK_BEAT_AT)) -ge "$_LOCK_BEAT_MIRROR_SECS" ]; then
    echo "  ⏳ $_desc 等锁中 已等待 ${_secs}s(心跳每 30s 刷新 tmp_log mtime 防停滞判据误杀; 后续每 ${_LOCK_BEAT_MIRROR_SECS}s 镜像一行)" | tee -a "$LOG"
    _LOCK_BEAT_AT="$_slept"
    _LOCK_BEAT_LOGGED=1
  fi
  return 0
}

# #239-J1: 通道包装层 —— 每次通道开始清零等锁观测状态, 收尾(成功/失败/被 kill 各路径)统一落
# 「等锁统计」并累加本轮指标。原实现整体下移为 _run_r2_upload_impl(不改其内部逻辑, 只改函数名)。
run_r2_upload() {
  local _desc="$1"
  R2_LOCK_WAIT_LAST=0
  _LOCK_BEAT_AT=0
  _LOCK_BEAT_LOGGED=0
  _run_r2_upload_impl "$@"
  local _rc=$?
  if [ "$R2_LOCK_WAIT_LAST" -gt 0 ]; then
    echo "  ⏳ $_desc 等锁统计: 最长等锁 ${R2_LOCK_WAIT_LAST}s(30s 粒度, 仅 ≥30s 的等待有留痕)" | tee -a "$LOG"
    R2_LOCK_WAIT_N=$((R2_LOCK_WAIT_N + 1))
    [ "$R2_LOCK_WAIT_LAST" -gt "$R2_LOCK_WAIT_MAX" ] && R2_LOCK_WAIT_MAX="$R2_LOCK_WAIT_LAST"
  fi
  return "$_rc"
}

# 子进程锁事件不能只留在即将删除的 tmp_log；快照计数避免读取期间追加造成漏行。
_mirror_r2_lock_events() {
  local events
  events="$(grep '^R2_LOCK: ' "$1" 2>/dev/null || true)"
  [ -n "$events" ] || return 0
  printf '%s\n' "$events" | awk -v seen="$_R2_LOCK_EVENTS_SEEN" 'NR > seen' >> "$LOG"
  _R2_LOCK_EVENTS_SEEN=$(printf '%s\n' "$events" | wc -l | tr -d ' ')
}

_run_r2_upload_impl() {
  local desc="$1"; shift
  local ch_timeout=""
  if [[ "${1:-}" =~ ^[0-9]+$ ]]; then
    ch_timeout="$1"; shift
  fi
  # 2026-10-28 按产物域分锁 + 锁等待梯度(只对本通道子进程生效, 不改全局 export):
  #   --lock-domain <d> ⇒ 子进程 R2_UPLOAD_LOCK_DOMAIN(域锁 EX + 全局 SH 屏障)
  #   --lock-wait   <n> ⇒ 子进程 R2_UPLOAD_LOCK_TIMEOUT(锁等待上限, 须 < 本通道内层预算)
  # 两参数在传给 upload_r2.py 之前剥离; 缺省(不传)= 沿用环境/内置默认(回落全局锁), 向后兼容。
  local _lock_domain="" _lock_wait=""
  if [ "${1:-}" = "--lock-domain" ]; then _lock_domain="${2:-}"; shift 2 2>/dev/null || shift; fi
  if [ "${1:-}" = "--lock-wait" ]; then _lock_wait="${2:-}"; shift 2 2>/dev/null || shift; fi
  local tmp_log pid rc
  tmp_log=$(mktemp)
  _R2_LOCK_EVENTS_SEEN=0
  env ${_lock_domain:+R2_UPLOAD_LOCK_DOMAIN="$_lock_domain"} \
      ${_lock_wait:+R2_UPLOAD_LOCK_TIMEOUT="$_lock_wait"} \
      "$PY" "$REPO/scripts/upload_r2.py" "$@" >"$tmp_log" 2>&1 &
  pid=$!
  # 主判据=停滞: 日志 mtime 超 N 秒无新增输出即判死(对齐 rclone --timeout 语义)。
  # #217②(2026-10-06): 阈值必须**严格 > 内层单请求 HTTP 超时**(R2_UPLOAD_HTTP_TIMEOUT,
  #   云上 .env=600), 否则内层仍在合法慢请求/重试时外层已先 kill = 梯度倒置(旧默认 300 < 600,
  #   是 10-05/10-06 verify-r2 单通道静默被误杀诱因之一)。
  # #258 C3(2026-10-17) 订正本段依据: 默认 900 的**真正不变量**只有「> 内层 HTTP 超时 且留梯度」
  #   (600 + 300 裕量), 与本文件无耦合的**任何外部脚本的 run_to 字面量**都不构成判据 ——
  #   旧注写的「= s06_snapshot.sh run_to 900 同口径/见该脚本 L132」已陈旧: s06 的 **shell 兜底
  #   字面量**现为 2760(#258 E1), 而其**工作段预算** 900 是 s06 自己的 `R2_UPLOAD_WORK_TIMEOUT`
  #   (来自 upload_r2.py 进程内计时, 本处停滞判据不参与该口径)。两处是**不同层**的独立参数,
  #   不该互相「同口径」; 想调本处阈值只按「> HTTP 超时 + 留裕量」定, 不必回看 s06。
  #   显式 R2_UPLOAD_STALL_SECS 若 ≤ HTTP 超时, 自动抬到 HTTP+300(防倒置回归, 打日志留痕)。
  local _http_to="${R2_UPLOAD_HTTP_TIMEOUT:-30}"
  case "$_http_to" in ''|*[!0-9]*) _http_to=30 ;; esac
  local _stall_secs="${R2_UPLOAD_STALL_SECS:-900}"
  case "$_stall_secs" in ''|*[!0-9]*) _stall_secs=900 ;; esac
  if [ "$_stall_secs" -le "$_http_to" ]; then
    echo "⚠ R2_UPLOAD_STALL_SECS=$_stall_secs ≤ 内层 HTTP 超时 ${_http_to}s(梯度倒置), 自动抬到 $((_http_to + 300))s" | tee -a "$LOG"
    _stall_secs=$((_http_to + 300))
  fi
  # 辅判据=低速(2026-10-11 改): 每 60s 采样日志已传字节(形如 (12345B)), 连续「窗口」时长增量 < 1MB
  # 且属批量上传(total>10)即判死; 但**接近完成(收尾阶段)豁免**(a2), 且窗口跟随内层 HTTP 超时(a1)。
  # 小通道/对账通道(verify-r2 无 [N/M] 进度行、upload-feed 单文件)不适用, 靠停滞判据 + 7200s 硬兜底。
  # 备份阶段进度行现在也带 (NB)(#364 S3 起 GET 下载/备份 PUT 统一格式), 仍不会误判: 备份期日志
  # 没有 `[N/M]` 行 ⇒ _batch_total=0 ⇒ 低速判据不启用; 且每 60s 采样把当时累计字节记进 _low_last,
  # 备份字节只在备份期被吸收, 不会算成主上传批次的增量。
  #   a1 窗口 = max(900, HTTP超时+300)(lib/upload_watchdog.sh): 旧硬编码 300 < 内层 600 ⇒ 梯度倒置,
  #      内层「600s 超时→退避→重试」自愈链被外层先杀; 900s > 内层自愈周期(≈675s) ⇒ 内层活着就杀不掉。
  #   a2 收尾豁免: M>10 且已完成 N ≥ M-2(只剩最后 ≤2 个文件)时低速崩不杀——8 线程池收尾必然 5 分钟
  #      零增量(其余线程早空闲无完成行), 杀它=下轮 marker→全量(200MB 级); 尾段等待由内层超时重试链
  #      ≤~3015s 收敛或告警, 真停滞仍由停滞判据 + 7200s 硬兜底守。
  local _low_win _low_need
  _low_win="$(r2_low_speed_window "$_http_to")"
  _low_need="$(r2_low_speed_need "$_low_win")"
  local _last_mtime _now _slept _cur_mtime
  _last_mtime=$(_fmt_mtime "$tmp_log")
  _slept=0
  local _batch_total=0 _batch_done=0 _upb=0 _low_last=0 _low_bad=0 _low_tail_logged=0
  while kill -0 "$pid" 2>/dev/null; do
    sleep 5
    _slept=$((_slept + 5))
    _now=$(date +%s)
    _cur_mtime=$(_fmt_mtime "$tmp_log")
    [ "$_cur_mtime" -gt "$_last_mtime" ] && _last_mtime=$_cur_mtime
    if [ $((_now - _last_mtime)) -ge "$_stall_secs" ]; then
      echo "⚠ $desc 停滞 ${_stall_secs}s 无日志输出, kill pid=$pid" | tee -a "$LOG"
      R2_KILLED="$R2_KILLED $desc"
      _dump_kill_tail "$tmp_log" "$desc"
      kill -TERM "$pid" 2>/dev/null; sleep 2
      kill -KILL "$pid" 2>/dev/null || true
      wait "$pid" 2>/dev/null || true
      _mirror_r2_lock_events "$tmp_log"
      rm -f "$tmp_log"
      return 1
    fi
    if [ "$_slept" -ge 7200 ]; then
      echo "⚠ $desc 总时长超 7200s 硬兜底, kill pid=$pid" | tee -a "$LOG"
      R2_KILLED="$R2_KILLED $desc"
      _dump_kill_tail "$tmp_log" "$desc"
      kill -TERM "$pid" 2>/dev/null; sleep 2
      kill -KILL "$pid" 2>/dev/null || true
      wait "$pid" 2>/dev/null || true
      _mirror_r2_lock_events "$tmp_log"
      rm -f "$tmp_log"
      return 1
    fi
    if [ $((_slept % 60)) -eq 0 ]; then
      # #239-J1: 等锁心跳低频镜像进主日志(首次即时, 之后每 _LOCK_BEAT_MIRROR_SECS 秒一行)。
      # 放在批次判定之前 ⇒ 不依赖 [N/M] 行, 对全部通道一视同仁(含小通道/对账通道)。
      _mirror_lock_heartbeat "$tmp_log" "$desc" "$_slept"
      _mirror_r2_lock_events "$tmp_log"
      # 取日志最后一个 [N/M] 进度行: N=已完成数(a2 收尾豁免用), M=批次总数(仅首批 >10 时固定, 与旧行为一致)。
      local _prog _pn _pm
      _prog=$(grep -Eo '\[[0-9]+/[0-9]+\]' "$tmp_log" 2>/dev/null | tail -1)
      if [ -n "$_prog" ]; then
        read -r _pn _pm <<<"$(r2_parse_progress "$_prog")"
        _batch_done="$_pn"
        if [ "$_batch_total" -le "$R2_LOW_SPEED_MIN_BATCH" ] && [ "$_pm" -gt 0 ]; then
          _batch_total="$_pm"
        fi
      fi
      _upb=$(grep -Eo '\([0-9]+B\)' "$tmp_log" 2>/dev/null | sed 's/(//; s/B)//' | awk '{s+=$1} END{print s+0}')
      if [ "$_batch_total" -gt "$R2_LOW_SPEED_MIN_BATCH" ] && [ $((_upb - _low_last)) -lt 1048576 ]; then
        _low_bad=$((_low_bad + 1))
      else
        _low_bad=0
        _low_tail_logged=0
      fi
      _low_last=$_upb
      if r2_low_speed_should_kill "$_low_bad" "$_low_win" "$_batch_total" "$_batch_done"; then
        echo "⚠ $desc 低速(近$((_low_win / 60))分钟字节增量<1MB, 完成 $_batch_done/$_batch_total), kill pid=$pid" | tee -a "$LOG"
        R2_KILLED="$R2_KILLED $desc"
        _dump_kill_tail "$tmp_log" "$desc"
        kill -TERM "$pid" 2>/dev/null; sleep 2
        kill -KILL "$pid" 2>/dev/null || true
        wait "$pid" 2>/dev/null || true
        _mirror_r2_lock_events "$tmp_log"
        rm -f "$tmp_log"
        return 1
      elif [ "$_low_bad" -ge "$_low_need" ] && [ "$_low_tail_logged" -eq 0 ] \
           && r2_tail_near_complete "$_batch_total" "$_batch_done"; then
        echo "  $desc 低速真空达 ${_low_win}s 但处于收尾阶段(完成 $_batch_done/$_batch_total), 跳过低速杀(a2 收尾豁免)" | tee -a "$LOG"
        _low_tail_logged=1
      fi
    fi
  done
  wait "$pid"; rc=$?
  _mirror_r2_lock_events "$tmp_log"
  # verify-r2 逐通道明细留存(2026-12-06 调研 Q2 + tester 周日回核异常分支 3): 模式行+通道
  # 摘要行进主日志可回溯(此前只镜像 awk 尾行, 明细随 tmp_log 删除不可反查); 「对账 N/M」进度
  # 行剔除(周日全量 ~3万 key 每 100 个一行会刷屏); FAILED_FILES/notify 告警失败行无 [verify-r2]
  # 前缀, 一并纳入才完整; 尾行由下方 awk 原样保留(与摘要批末尾重复一次, 无害)。其余通道
  # desc≠verify-r2 不进特判, 行为零变化; 看门狗 kill 分支在 wait 前 return, 不受影响。
  if [ "$desc" = "verify-r2" ]; then
    grep -E '\[verify-r2\]|FAILED_FILES|^⚠ notify 告警发送失败' "$tmp_log" 2>/dev/null \
      | grep -vE '对账 [0-9]+/[0-9]+' | tee -a "$LOG"
    # #462 修⑤(2026-12-29, RCA §3.5): 补传明细 [N/M] 行镜像进主日志(封顶 200 行防刷屏,
    # 超限给截断计数行) —— 此前明细只在 tmp_log, 删除后无法审计「补传到底动了哪些 key」。
    # 注: 对账进度行同为 [N/M] 形态但已带「对账 N/M」文字, 上面第二段 grep 已剔除;
    # 此处抓的是 _upload_glob 补传批的明细行(无 [verify-r2] 前缀, 形态如 "[3/51] ✓ nav_007.json")。
    _detail_n=$(grep -cE '^\[[0-9]+/[0-9]+\]' "$tmp_log" 2>/dev/null || true)
    if [ "${_detail_n:-0}" -gt 0 ]; then
      grep -E '^\[[0-9]+/[0-9]+\]' "$tmp_log" 2>/dev/null | head -n 200 | tee -a "$LOG"
      if [ "$_detail_n" -gt 200 ]; then
        echo "  ... 补传明细 ${_detail_n} 行, 仅镜像前 200 行(#462)" | tee -a "$LOG"
      fi
    fi
  fi
  awk '!/^R2_LOCK: / {last=$0} END {if (last != "") print last}' "$tmp_log" | tee -a "$LOG"
  rm -f "$tmp_log"
  return "$rc"
}

echo "-> 上传 lab/trade_sim/index/industry/public_fund/etf_score/data-large/all-data/kelly-snapshots 到 R2 ..." | tee -a "$LOG"
# 阶段3：数据唯一走 R2，上传失败需 notify 告警让 schedule_monitor 发现(收尾统一告警见下方)
R2_FAIL=""
# 交付失败只在全部有界补传之后返回；不让通知/轻量对账覆盖 purge 的精确结果。
R2_DELIVERY_FAIL=0
R2_PURGE_FAIL=0

# ---- 通道级告警延后(2026-12-04, R2 告警降噪试点) ----
# 背景: 此前 upload_r2.py 通道一旦 ok!=total 就**在对账之前**发 critical,而本脚本收尾的
# verify-channels 轻量对账往往判定「数据完整=看门狗超时噪音」(12-03 all-data 22/33 即此形态)。
# 现改为: 通道失败只落记录(JSONL),由 finalize_verify 在对账后统一判定 ——
#   对账通过 → 结构化日志(含任务/通道/数字/结论),不发 critical;
#   对账失败 → **一条**聚合 critical(含任务/通道/失败文件数/对账缺口数/补传状态)。
# 旧行为回滚: R2_DEFER_CHANNEL_ALERT=0(通道级即时 critical 恢复;收尾聚合仍在,短时双告警属预期)。
# 记录文件不可建 ⇒ 不设开关,通道级告警保持即时(绝不静默)。
R2_CHANNEL_FAIL_RECORD_OWNED=""
if [ -z "${R2_CHANNEL_FAIL_RECORD:-}" ]; then
  R2_CHANNEL_FAIL_RECORD="$(mktemp "${TMPDIR:-/tmp}/r2_channel_fail.XXXXXX" 2>/dev/null || true)"
  [ -n "$R2_CHANNEL_FAIL_RECORD" ] && R2_CHANNEL_FAIL_RECORD_OWNED=1
fi
if [ -n "${R2_CHANNEL_FAIL_RECORD:-}" ] && [ "${R2_DEFER_CHANNEL_ALERT:-1}" != "0" ]; then
  export R2_DEFER_CHANNEL_ALERT=1
  export R2_CHANNEL_FAIL_RECORD
  echo "通道级告警延后: 失败先落记录 $R2_CHANNEL_FAIL_RECORD, 收尾对账后统一判定" | tee -a "$LOG"
else
  echo "⚠ R2 通道失败记录文件不可用或降噪开关已关(R2_DEFER_CHANNEL_ALERT=0), 通道级告警保持即时 critical" | tee -a "$LOG"
fi

# Queue-owned immutable proofs survive waiting callers. Existing legacy marker remains a wakeup.
PENDING_FILE="${R2_UPLOAD_ASYNC_PENDING:-/tmp/trade_r2_upload_async.pending}"
_pending_prepare() {
  _PENDING_TMP="$(mktemp -d "${TMPDIR:-/tmp}/r2-pending-batch.XXXXXXXX")" || return 1
  export R2_EXPORT_PENDING_BATCH="$_PENDING_TMP/batch.json"
  export R2_EXPORT_CONTEXT_RESULT_PATH="$_PENDING_TMP/result.json"
  "$PY" "$REPO/scripts/r2_pending_context.py" snapshot --batch "$R2_EXPORT_PENDING_BATCH" >> "$LOG" 2>&1
}
_pending_finish() {
  if [ "$R2_PHASE_FAIL" -eq 0 ]; then
    "$PY" "$REPO/scripts/r2_pending_context.py" finish --batch "$R2_EXPORT_PENDING_BATCH" \
      --result "$R2_EXPORT_CONTEXT_RESULT_PATH" --phase-ok >> "$LOG" 2>&1 || touch "$PENDING_FILE"
  else
    "$PY" "$REPO/scripts/r2_pending_context.py" finish --batch "$R2_EXPORT_PENDING_BATCH" \
      --result "$R2_EXPORT_CONTEXT_RESULT_PATH" >> "$LOG" 2>&1 || touch "$PENDING_FILE"
  fi
  rm -f -- "$R2_EXPORT_PENDING_BATCH" "$R2_EXPORT_CONTEXT_RESULT_PATH"
  rmdir -- "$_PENDING_TMP" 2>/dev/null || true
  unset R2_EXPORT_PENDING_BATCH R2_EXPORT_CONTEXT_RESULT_PATH
}

# 数据上传通道(不含 verify-r2/purge-low-freq: 对账/清理非「新数据上线」, 补跑无需重复)。
# 初次与并发跳过补跑共用; run_r2_upload 看门狗估算口径与 deploy.sh 原 R2 段完全一致(见上)。
upload_data_channels() {
  # 每轮数据通道开始 = 收尾判定尚未完成(EXIT trap 兜底判据; catch-up 轮同样适用)。
  R2_FINALIZE_DONE=0
  R2_PHASE_FAIL=0
  run_r2_upload "upload-lab" 900 --lock-domain lab --lock-wait 600 upload-lab || { echo "⚠ upload-lab 失败/超时,继续" | tee -a "$LOG"; R2_PHASE_FAIL=1; R2_FAIL="$R2_FAIL upload-lab"; }
  run_r2_upload "upload-trade-sim" 900 --lock-domain trade_sim --lock-wait 600 upload-trade-sim || { echo "⚠ upload-trade-sim 失败/超时,继续" | tee -a "$LOG"; R2_PHASE_FAIL=1; R2_FAIL="$R2_FAIL upload-trade-sim"; }
  # 2026-09-15 R2 上传增量化(设计文档 §3.5): trade-sim-json 全量 370MB@4.2Mbps=739s+连接开销,
  # 900s 周日/首跑全量偏紧(09-14 17:50 update_all exit 143 事故根因之一), 放宽 1800s 留 2 倍余量(仿 fund-nav)。
  run_r2_upload "upload-trade-sim-json" 1800 --lock-domain trade_sim_data --lock-wait 1200 upload-trade-sim-json || { echo "⚠ upload-trade-sim-json 失败/超时,继续" | tee -a "$LOG"; R2_PHASE_FAIL=1; R2_FAIL="$R2_FAIL upload-trade-sim-json"; }
  run_r2_upload "upload-index" 900 --lock-domain index --lock-wait 600 upload-index || { echo "⚠ upload-index 失败/超时,继续" | tee -a "$LOG"; R2_PHASE_FAIL=1; R2_FAIL="$R2_FAIL upload-index"; }
  # #253-c1(2026-10-17): 上面这三通道(trade-sim / trade-sim-json / index)的周日 full 若落在白天
  #   禁窗(8:00-23:00)会延后到夜间/次日凌晨轮(白天轮走平日增量, 秒级);00:00-07:59 与 ≥23:00
  #   放行 full —— 依据「同通道凌晨 100% 成功 vs 傍晚 0/2 被看门狗低速 kill」
  #   (docs/ops/watchdog-tradesim-slowkill-20261011.md §5-c1);
  #   开关与日志见 upload_r2.py _NIGHT_FULL_DEFER_CHANNELS / 延后分支。
  # ETF 全史日K etf/{code}-all.json -> R2 etf/ 前缀(#10 ETF弹窗长历史, 2026-08-22; 1532只~87MB, 8线程并发)
  # 2026-08-23: 改增量上传(upload_r2.py 状态清单只传变化文件)+ 本通道超时放宽 900s(根治间歇超时告警);
  # 首跑/每周日强制全量一次防状态漂移, 增量正常秒级~分钟级完成。
  run_r2_upload "upload-etf-hist" 900 --lock-domain etf --lock-wait 600 upload-etf-hist || { echo "⚠ upload-etf-hist 失败/超时,继续" | tee -a "$LOG"; R2_PHASE_FAIL=1; R2_FAIL="$R2_FAIL upload-etf-hist"; }
  # 基金全史净值 nav_bucket/{xx}.json(256 桶) -> R2 nav_bucket/ 前缀(#11 基金弹窗净值走势, 2026-08-25;
  # 2026-09-23 桶化 §9B: PUT 次数固定 256 上传耗时有界)。
  run_r2_upload "upload-accum-nav" 900 --lock-domain accum_nav --lock-wait 600 upload-accum-nav || { echo "⚠ upload-accum-nav 失败/超时,继续" | tee -a "$LOG"; R2_PHASE_FAIL=1; R2_FAIL="$R2_FAIL upload-accum-nav"; }
  run_r2_upload "upload-industry" 900 --lock-domain industry --lock-wait 600 upload-industry || { echo "⚠ upload-industry 失败/超时,继续" | tee -a "$LOG"; R2_PHASE_FAIL=1; R2_FAIL="$R2_FAIL upload-industry"; }
  run_r2_upload "upload-public-fund" 900 --lock-domain public_fund --lock-wait 600 upload-public-fund || { echo "⚠ upload-public-fund 失败/超时,继续" | tee -a "$LOG"; R2_PHASE_FAIL=1; R2_FAIL="$R2_FAIL upload-public-fund"; }
  run_r2_upload "upload-etf-score" 900 --lock-domain etf_score --lock-wait 600 upload-etf-score || { echo "⚠ upload-etf-score 失败/超时,继续" | tee -a "$LOG"; R2_PHASE_FAIL=1; R2_FAIL="$R2_FAIL upload-etf-score"; }
  # 2026-09-23 ③ + 2026-09-24 P2-sdc 补齐: upload-data-large / upload-kelly-parts / upload-kelly-parts-sdc
  # 改走「按字节量估算超时」(run_r2_upload 不传第二参): 9-23 21:00 backfill_evening 近全量 190MB
  # (跨境 ~150KB/s 需 950-1270s)被固定 900s 看门狗 kill → 27 个 R2 缺口。增量字节小→估算超时小。
  run_r2_upload "upload-data-large" --lock-domain data --lock-wait 600 upload-data-large || { echo "⚠ upload-data-large 失败/超时,继续" | tee -a "$LOG"; R2_PHASE_FAIL=1; R2_FAIL="$R2_FAIL upload-data-large"; }
  run_r2_upload "upload-kelly-parts" --lock-domain kelly_parts --lock-wait 600 upload-kelly-parts || { echo "⚠ upload-kelly-parts 失败/超时,继续" | tee -a "$LOG"; R2_PHASE_FAIL=1; R2_FAIL="$R2_FAIL upload-kelly-parts"; }
  run_r2_upload "upload-kelly-parts-sdc" --lock-domain kelly_sdc --lock-wait 600 upload-kelly-parts-sdc || { echo "⚠ upload-kelly-parts-sdc 失败/超时,继续" | tee -a "$LOG"; R2_PHASE_FAIL=1; R2_FAIL="$R2_FAIL upload-kelly-parts-sdc"; }
  run_r2_upload "upload-kelly-snapshots" 900 --lock-domain kelly_snapshots --lock-wait 600 upload-kelly-snapshots || { echo "⚠ upload-kelly-snapshots 失败/超时,继续" | tee -a "$LOG"; R2_PHASE_FAIL=1; R2_FAIL="$R2_FAIL upload-kelly-snapshots"; }
  # feed.xml 走 R2（2026-08-10）：gen_rss 生成的 RSS 上传到 R2 data/feed.xml，不再 git push
  run_r2_upload "upload-feed" 900 --lock-domain data --lock-wait 600 upload-data-files feed.xml || { echo "⚠ upload feed.xml 失败/超时,继续" | tee -a "$LOG"; R2_PHASE_FAIL=1; R2_FAIL="$R2_FAIL upload-feed"; }
  # Snapshot immediately before the final shared channel: later exports during long channels join this pass.
  if _pending_prepare; then
  run_r2_upload "upload-all-data" 900 --lock-domain data --lock-wait 600 upload-all-data || { echo "⚠ upload-all-data 失败/超时,继续" | tee -a "$LOG"; R2_PHASE_FAIL=1; R2_FAIL="$R2_FAIL upload-all-data"; }
    _pending_finish
  else
    echo "✗ pending snapshot failed; registrations preserved for next normal worker" | tee -a "$LOG"
    R2_PHASE_FAIL=1
  fi
}

# 收尾统一告警(与 deploy.sh 段2 R2_FAIL 段同款, 2026-09-11 噪音根治 + 2026-09-21 verify-channels 降噪):
# 通道失败先做轻量对账(verify-channels 抽查最新关键文件 R2 HEAD vs 本地 md5/size, keep-alive 复用)。
# 对账全通过 → 结构化日志不告警(噪音: 看门狗超时 kill 数据已传完); 真缺口/verify-r2 本身失败 → --severe 告警。
# 2026-12-04 降噪: 通道级失败已由 upload_r2.py 延后落记录(R2_CHANNEL_FAIL_RECORD), 本函数在对账后统一
# 判定 —— 对账通过只留结构化日志; 对账失败发**一条聚合** critical(任务/通道/失败文件数/对账缺口数/
# 补传状态/无记录通道), 不再按通道刷屏(同一轮多通道失败 = 本条消息一次)。
finalize_verify() {
  if [ -n "$R2_FAIL" ]; then
    echo "⚠ R2 上传有失败通道:$R2_FAIL (异步跑完, 收尾统一告警)" | tee -a "$LOG"
    # #177: R2_KILLED 传给 verify-channels, 被看门狗超时 kill 的通道不适用轻量对账静音, 保留告警。
    R2_KILLED="$R2_KILLED" "$PY" "$REPO/scripts/upload_r2.py" verify-channels $R2_FAIL > /tmp/r2_verify_channels_async.log 2>&1
    _vc_rc=$?
    _cfr="${R2_CHANNEL_FAIL_RECORD:-}"
    if [ "$_vc_rc" -eq 0 ]; then
      # 结构化留痕(绝不静默): 任务/通道/计数/结论全落主日志, 但不进 critical 通道。
      _report=""
      if [ -n "$_cfr" ]; then
        _report="$("$PY" "$REPO/scripts/upload_r2.py" channel-fail-report "$_cfr" --expect ${R2_FAIL:-} 2>>"$LOG" | tr '\n' ' ' || true)"
        if [ -z "$_report" ]; then
          echo "⚠ channel-fail-report 无输出(本轮记录为空或读取失败, 详见日志); notice 仅含通道清单" | tee -a "$LOG"
        fi
      fi
      echo "R2_CHANNEL_FAIL_DEFERRED_RESOLVED: verify=pass task=r2_upload_async.sh channels=$R2_FAIL; ${_report:-无本轮通道失败记录}; conclusion=轻量对账通过(R2 数据完整/已补传), 判定为看门狗超时噪音, 不发 critical(本行即结构化留痕)" | tee -a "$LOG"
      # 返修 F5: 对账通过后清空本轮记录, 防后续 catch-up 轮把已消化通道重复计入(下一轮只累计新失败)。
      if [ -n "$_cfr" ] && [ -s "$_cfr" ]; then
        : > "$_cfr"
        echo "R2_CHANNEL_FAIL_RECORD_CLEARED: 对账通过, 本轮记录已清空(下一轮只累计新失败)" | tee -a "$LOG"
      fi
    else
      R2_DELIVERY_FAIL=1
      echo "✗ R2 失败通道轻量对账未通过(verify-channels rc=$_vc_rc, 待核查并照常告警):$R2_FAIL" | tee -a "$LOG"
      _vc_tail="$(tail -8 /tmp/r2_verify_channels_async.log 2>/dev/null | sed 's/</\&lt;/g; s/>/\&gt;/g' | tr '\n' ' ')"
      # 对账缺口条数(verify-channels 的 LIGHT_CHECK_FAILED: bad=N; 只读数字, 不改对账判据)。
      _vc_bad="$(grep -Eo 'bad=[0-9]+' /tmp/r2_verify_channels_async.log 2>/dev/null | tail -1 | cut -d= -f2 || true)"
      _report_html=""
      if [ -n "$_cfr" ]; then
        _report_html="$("$PY" "$REPO/scripts/upload_r2.py" channel-fail-report "$_cfr" --format html --expect ${R2_FAIL:-} 2>>"$LOG" || true)"
        if [ -z "$_report_html" ]; then
          echo "⚠ channel-fail-report 无输出(本轮记录为空或读取失败, 详见日志); 聚合正文退回通道清单 + verify 详情" | tee -a "$LOG"
        fi
      fi
      # 返修 F4: 用 notify --result-file 判定本轮聚合 critical 是否被 dedup 窗口抑制; 抑制也要留结构化日志
      # (降噪优先 = 本轮接受不额外通知, 但不能完全无痕)。
      _rf="$(mktemp "${TMPDIR:-/tmp}/r2_notify_result.XXXXXX" 2>/dev/null || true)"
      "$PY" "$REPO/scripts/notify.py" "[告警] R2上传失败" "r2_upload_async.sh R2 上传部分通道失败(轻量对账未通过，待核查):$R2_FAIL<br>任务: r2_upload_async.sh(异步上传批次)<br>${_report_html:-本轮通道失败记录为空或读取失败(见日志; 下方 verify-channels 详情仍有效)}<br>对账缺口: bad=${_vc_bad:-未知}(verify-channels 报的不一致/待验条数, 每通道最多列 5 条)<br>补传状态: 通道级未自动重试; verify-r2 同轮补传结果见日志(通道上传失败不阻断其对账补传)<br>需要人工确认失败通道文件是否已补传/需手动补刷: bash scripts/upload_r2.py upload-all-data<br>verify-channels 详情: $([ -n "$_vc_tail" ] && echo "$_vc_tail" || echo 无输出)${R2_KILL_CTX}<br>日志: $LOG" --severe --from-prefix "[告警]" --dedup-key deploy_r2_upload_fail --dedup-window 21600 ${_rf:+--result-file "$_rf"} 2>&1 | tee -a "$LOG" || true
      _notify_status=""
      if [ -n "$_rf" ] && [ -f "$_rf" ]; then
        _notify_status="$(sed -n 's/.*"status"[[:space:]]*:[[:space:]]*"\([a-z_]*\)".*/\1/p' "$_rf" | head -1)"
      fi
      if [ "$_notify_status" = "suppressed" ]; then
        _sup_detail="$(printf '%s' "$_report_html" | grep -o '通道失败记录: [0-9]* 个通道, [0-9]* 个文件失败' | head -1)"
        echo "R2_CHANNEL_FAIL_DEDUP_SUPPRESSED: verify=fail dedup_key=deploy_r2_upload_fail window=21600 通道=$R2_FAIL; ${_sup_detail:-本轮失败文件数见日志}; bad=${_vc_bad:-未知}; conclusion=本轮聚合 critical 被 dedup 窗口抑制(未额外通知, 缺口状态以窗口内首次告警为准)" | tee -a "$LOG"
      fi
      rm -f -- "$_rf" 2>/dev/null || true
      unset _vc_bad _report_html _rf _notify_status _sup_detail
    fi
    unset _vc_rc _vc_tail _report _cfr
  fi
  # 返修 F3: 已走到收尾判定(不论有无失败/是否告警) ⇒ EXIT trap 不再补「异常退出」告警。
  R2_FINALIZE_DONE=1
}

# 初次: 数据通道 + verify-r2 对账 + purge 收尾
upload_data_channels
# 2026-09-15 层3 防漏传机检(设计文档 §3.4): 周期全量对账, 周日全量+平日增量自适应。
# 2026-09-21 R2 根治: watchdog 1800→7200(周日全量 ~3万 key 逐个 HEAD + keep-alive 复用省握手)。
# 周日 force_full 全量由 upload_r2.py weekday==6 触发(漂移防护, 本脚本不取消)。
run_r2_upload "verify-r2" 7200 --lock-wait 6000 verify-r2 || { echo "⚠ verify-r2 失败/超时,继续" | tee -a "$LOG"; R2_FAIL="$R2_FAIL verify-r2"; }
# 末尾统一 purge 低频文件(决策清单项5+项8, 2026-08-18): 低频文件(LOW_FREQ 3600s 档) CF 会把
# max-age 拉长成 4h edge 残留, 上传时 purge 若失败/漏跑前端读最长 4h 旧版。purge 失败独立告警。
R2_PURGE_RUN_ID="${LOG##*/}" R2_PURGE_RESULT_PATH="${LOG%.log}.purge.json" \
run_r2_upload "purge-low-freq" 900 --lock-wait 600 purge-low-freq || {
  R2_PURGE_FAIL=1
  R2_DELIVERY_FAIL=1
  echo "⚠ purge-low-freq 失败/超时, 低频文件 edge cache 可能残留 4h 旧版" | tee -a "$LOG"
  "$PY" "$REPO/scripts/notify.py" "[告警] R2 末尾 purge 低频文件失败" \
    "r2_upload_async.sh 末尾统一 purge 低频文件失败(purge-low-freq 命令失败/超时)，CF edge cache 低频文件可能残留最长 4h 旧版。<br>建议手动重试: bash scripts/upload_r2.py purge-low-freq<br>日志: $LOG" \
    --severe --from-prefix "[告警]" --dedup-key deploy_purge_low_freq_fail --dedup-window 1800 2>&1 | tee -a "$LOG" || true
}
finalize_verify

# 并发跳过补跑(2026-10-04 ③): 有 async 在本次运行期间被锁跳过 → 其 export 可能含本实例
# 已传通道之后落地的新文件 → 增量补跑数据通道一次(幂等只传变化文件, 不含 verify/purge)。
# 单标记语义: 任意次跳过 = 补跑一次读当前本地文件, 覆盖全部被跳过 export 的最新态。
if [ -f "$PENDING_FILE" ]; then
  echo "→ pending requests remain: one bounded data-channel catch-up; late arrivals stay for next normal worker" | tee -a "$LOG"
  upload_data_channels
  finalize_verify
fi

# #239-J1: 收尾汇总加「等锁次数 / 最长等锁时长」两指标(既有收尾 banner 同位, 按现有格式追加)
echo "R2交付汇总: 上传失败记录=$R2_FAIL purge失败=$R2_PURGE_FAIL purge回执=${LOG%.log}.purge.json (缺失或pending不代表成功)" | tee -a "$LOG"
# 2026-11-30 体检 P1-3: 本轮全部通道对账通过 ⇒ 补一条 [恢复] 并入当日摘要(no open 则 noop)。
if [ "$R2_DELIVERY_FAIL" -eq 0 ]; then
  "$PY" "$REPO/scripts/notify.py" --recover-key deploy_r2_upload_fail \
    "[恢复] deploy_r2_upload_fail 已恢复" \
    "r2_upload_async 本轮上传/对账全部通过, 此前 R2 上传失败事件已恢复。" \
    --from-prefix "[恢复]" >> "$LOG" 2>&1 || true
fi
echo "=== r2_upload_async 结束 $(date '+%Y-%m-%d %H:%M:%S') 退出码=$R2_DELIVERY_FAIL 等锁: 次数=$R2_LOCK_WAIT_N 最长=${R2_LOCK_WAIT_MAX}s ===" | tee -a "$LOG"
exit "$R2_DELIVERY_FAIL"
