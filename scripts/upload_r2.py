#!/usr/bin/env python3
"""R2 (S3 兼容) 上传 - Python 标准库 SigV4 签名(不依赖 boto3/awscli)。

凭证从 .env 读(.gitignore 已忽略)。用法:
  python3 scripts/upload_r2.py list                       # 列 bucket 对象
  python3 scripts/upload_r2.py upload <本地> <r2key>      # 上传单文件
  python3 scripts/upload_r2.py upload-lab                 # 上传 lab/*.json (gzip 压缩上传)
  python3 scripts/upload_r2.py upload-trade-sim           # 上传 trade_sim_*.html -> trade_sim/
                                                          # (gzip 压缩上传; R2_TRADESIM_GZIP=0 全体回滚明文)
  python3 scripts/upload_r2.py upload-index               # 上传 data/index/*.json -> index/
  python3 scripts/upload_r2.py upload-industry            # 上传 data/industry-* -> industry/
  python3 scripts/upload_r2.py upload-public-fund         # 上传 data/public_fund* -> public_fund/
  python3 scripts/upload_r2.py upload-offshore-fund       # 上传 data/offshore_fund* -> offshore_fund/ (定时链已停用,仅手动使用)
  python3 scripts/upload_r2.py upload-data-large          # 上传 data/ 顶层 >1MB .json -> data/
  python3 scripts/upload_r2.py upload-all-data            # 上传 data/ 全量小 .json -> data/ (阶段1a双写)
  python3 scripts/upload_r2.py upload-db                  # 每日 DB 备份推 R2(signal-backup2, 独立新账号)
  python3 scripts/upload_r2.py upload-claude-backup [path] # Claude 自我备份 tar.gz -> signal-backup2/claude-backup/
  python3 scripts/upload_r2.py download-db <name> [dir]   # 下载最新备份(解压后.db路径到stdout)
  python3 scripts/upload_r2.py upload-large-json [--dry-run]  # 大 JSON 私有桶备份(signal-backup2/large-json/, #126 固定前缀)

跨账号路由(#178, 2026-10-05): 备份桶已迁至独立 CF 账号新桶 signal-backup2(独立免费额度),
  按目标桶路由端点/凭据(见 _route_bucket): 目标桶 == R2_BACKUP2_BUCKET → R2_BACKUP2_* 新账号,
  其余(主桶 signal-data + 老备份桶 signal-backup legacy) → R2_S3_* 老账号。
  老桶 signal-backup 存量不搬, 只切今后新写(老桶存量靠其 lifecycle 自然回收)。

测试隔离三件套(F1, 2026-09-26, 严禁写生产 R2):
  1) STATICDATA_REPO=/tmp/xxx —— 指向 /tmp 临时 staticdata git 克隆(见 docs/ops/large-json-out-of-git-20260925.md §5.1)。
  2) R2_BACKUP_BUCKET=不存在的桶名(如 demo-nowhere)—— 指向不存在的桶实测 404, 不污染真实备份桶(signal-backup2)。
  3) upload-large-json --dry-run(或 async 侧 STATICDATA_BACKUP_SKIP_R2_UPLOAD=1)—— 只打印将上传清单与计划动作,
     不 PUT / 不 DELETE / 不重写 manifest / 不跑 prune, 全程零 R2 接触。

--dry-run 契约(#116 2026-09-27, #441 2026-12-25 修复「假演练」): 只对 _DRY_RUN_CONSUMERS 白名单内的通道
有效; 白名单外的命令传 --dry-run → 硬报错非零退出(2026-09-26 教训: --dry-run 被 __main__ 静默移除后
这些命令仍真写生产桶)。
  · #441 前病史: 白名单把 upload-offshore-fund / upload-fund-score 等列为 dry-run 消费方, 但它们走
    _upload_glob / s3_request 均无 _DRY_RUN 分支 ⇒ --dry-run 仍真写生产桶(#438 又把 fund_score 扩到两前缀)。
  · #441 修复: 在**统一写出口**三重短路——s3_request 写方法(PUT/DELETE/POST)、_upload_glob 全通道、
    purge_cache 的 POST /api/purge-cache 都在 _DRY_RUN 下只打印将执行动作(prefix/key)并返回成功, 零网络写;
    读(GET/HEAD)不短路。白名单内全部命令由此真正零写; 白名单外命令仍硬报错(行为不变)。
  · 隔离手段: 对不消费 --dry-run 的命令(白名单外)仍只能靠 R2_BACKUP_BUCKET=<不存在的桶名>(实测 404 零污染)。
"""
import os, sys, re, io, gzip, hashlib, hmac, http.client, datetime, ssl, json, time, threading, fcntl, atexit
from pathlib import Path
from urllib.parse import urlparse, quote, unquote

sys.path.insert(0, str(Path(__file__).absolute().parent))
from pick_repo import code_root, data_root, staticdata_root  # noqa: E402  (#384 批4/批5: 三个根唯一权威入口)

try:  # C 方案(2026-10-23): 等锁超时时只读探测「持锁进程」, 写进 fail-closed 提示。
    # 辅助模块缺失/异常也不得影响上传主流程(fail-safe): 退化为「探测不到」空串。
    from r2_lock_probe import probe_lock_holder  # noqa: E402
except Exception:  # noqa: BLE001
    def probe_lock_holder(_lock_path, _max_items=3):  # noqa: D401
        return ""

# 锁路径推导 + 产物域白名单的唯一实现(r2_lock_paths.py): 探针/审计/本文件同源, 不各写一份。
# 该模块与本文件同目录, 按脚本运行时 sys.path[0] 即 scripts/; 缺失 = ImportError 响亮失败
# (宁可取锁报错也不静默退化成无锁并发)。
#
# 但本文件也会被 importlib 加载(verify_backup.sh 的内嵌 python、docs/scripts/restore_r2_db_backup.py):
# 那时 `python -` 的 sys.path[0] 是 **cwd**, 生产 unit 的 cwd 是 REPO 根 ⇒ 同目录模块不可见。
# 2026-10-29 P0: 10-28 上线的备份演练因此在云上一次都没真跑过(存在性预判恒 ERR)。
# 修法: 只在"已经找不到"的分支里补 sys.path(引擎位置=载荷侧, 一处根治所有加载方);
# 不做无条件 insert —— 那会把 scripts/ 顶到搜索路径最前, 以后 scripts/ 里若出现与标准库同名的
# 文件(json.py 之类)会把全仓 import 打歪。
try:
    import r2_lock_paths as _rlp  # noqa: E402
except ModuleNotFoundError:
    import os as _os, sys as _sys
    _sys.path.insert(0, _os.path.dirname(_os.path.realpath(__file__)))
    import r2_lock_paths as _rlp  # noqa: E402

from r2_safe_write import SafeWriter, UnsafeWrite, protected as _protected_key, PAIR as _OVERFIT_PAIR

from r2_export_proof import build_export_manifest, load_run_proof, proof_matches, load_pending_contexts

# G3/G4(2026-11-15): 备用机同步清单生产者(standby/manifest_latest.json)在
# standby_manifest.py, 由 dispatch 的 `standby-manifest` 分支**惰性 import**(默认关)。
# 不做模块级 import: 本文件会被「只复制 upload_r2.py 的单文件树」(单测/恢复链)加载,
# 硬依赖同目录模块会让那些加载方 ModuleNotFoundError(test_345 A1 守卫用例如实抓到)。

# stdout 行缓冲:遇换行就 flush,防止 `| tee -a` 管道时 block-buffered
# 致 industry(268文件~10分钟)等长任务日志静默被误判卡死。
# Python 3.7+ 支持。覆盖 intraday/deploy/手动所有调用场景。
sys.stdout.reconfigure(line_buffering=True)

ROOT = Path(__file__).resolve().parent.parent
# 静态数据目录：优先用 REPO env(launchd 设 trade-data,采集器写此处),
# 回退 ROOT(trade)。trade-data/scripts 是 trade/scripts 的 symlink,
# ROOT 经 .resolve() 解析到 trade/,但采集器写 trade-data/static-site/data/,
# 故 upload 命令必须用 REPO 才能读到采集器刚写的实时数据(非 deploy rsync 后的 trade/)。
STATIC_DIR = Path(os.environ.get("REPO", str(ROOT))) / "static-site"

# --dry-run 全局标志(验收自测用, 设计文档 §7 验收①): 引擎只打印「将传 N/M」不 PUT。
# 由 __main__ 解析 --dry-run 后置 True; 各通道函数不逐处传参, 引擎默认 dry_run=None 时读此全局。
_DRY_RUN = False


# ---- REPO 缺省分级闸 (2026-08-22, #75) ----
# 捕获须在 load_env() 之前(下方 L146),防 .env setdefault 污染判定(加注释钉死顺序)。
_RAW_REPO = os.environ.get("REPO")            # 原始 env,捕获时机早于 load_env
REPO_EXPLICIT = bool(_RAW_REPO)

# A 类与 REPO 无关(读显式路径或私有桶固定 key)→ 放行
# upload-large-json(2026-09-25): 读 STATICDATA_REPO 显式路径 + 私有桶 signal-backup 固定 key, 与 REPO/STATIC_DIR 无关 → A 类
_A_CLASS = {"list", "upload", "upload-claude-backup", "upload-decommissioned", "download-db", "delete", "clean-data-backup", "upload-large-json",
            # channel-fail-report(2026-12-04): 只读显式路径的记录文件并打印摘要, 与 REPO/STATIC_DIR 无关。
            "channel-fail-report"}
# B 类 design 合法回退:生成器按 __file__ 写 trade 树,trade-data 侧天然缺/滞后(update_lab.sh rsync 补偿)→ 白名单放行
_TRADE_FALLBACK_OK = {"upload-lab", "upload-trade-sim", "upload-trade-sim-json"}

# --dry-run 消费命令白名单(#116, 2026-09-27): 只有这些命令接受 --dry-run。其余命令传 --dry-run = 用户/测试
# agent 误用 → __main__ 硬报错非零退出, 防「flag 被静默移除 + 命令仍真写生产桶」(2026-09-26 集成测试真写过生产 R2 的教训)。
# #441(2026-12-25 修复「假演练」): 白名单内全部命令的零写由三重统一出口保证——s3_request 写方法(PUT/DELETE/POST)、
# _upload_glob 全通道、purge_cache 的 POST; 不再依赖每个命令各自实现 dry_run 分支(旧注释「upload-intraday/upload-data-files
# 走 _upload_glob 无 dry_run 分支」已过时——_upload_glob 现有 _DRY_RUN 短路, 但这两条命令仍不在白名单、传 --dry-run 照旧硬报错)。
# 新增命令若要实现 dry-run 必须加进本集合, 否则会被拒。
_DRY_RUN_CONSUMERS = {
    "upload-lab", "upload-trade-sim", "upload-trade-sim-json", "upload-index", "upload-etf-hist",
    "upload-fund-nav", "upload-accum-nav", "upload-industry", "upload-public-fund",
    "upload-offshore-fund", "upload-fund-score", "upload-etf-score", "upload-kelly-parts",
    "upload-kelly-parts-sdc", "upload-kelly-snapshots", "upload-data-large", "upload-all-data",
    "upload-large-json", "upload-turnover",
}


# ---- export-guard 判据 (2026-10-03, 根治「本机误传 R2」事故) ----
# 生产写入方 = sys.platform != "darwin" AND str(ROOT).startswith("/home/")。
# 两条都是进程/路径事实,不经 env、无法被 REPO 注入伪装(事故即 export.py 注入
# REPO=本机树路径, 让 guard 的 REPO_EXPLICIT 提前 return 放行)。
def _is_production_writer() -> bool:
    return sys.platform != "darwin" and str(ROOT).startswith("/home/")


# 只写私有桶(signal-backup2)的上传命令: 本机开发树仍允许(不污染公共 R2)。
_PRIVATE_ONLY_CMDS = {"upload-db", "upload-large-json", "upload-claude-backup", "upload-decommissioned",
                      "standby-manifest",
                      "upload-state-capture"}
# 不写 R2 对象的命令；verify-r2 会自动补传，必须经过公共桶写门禁。
_READ_ONLY_CMDS = {"list", "download-db", "verify-channels", "purge-low-freq", "channel-fail-report"}


def _is_public_bucket_write(cmd: str) -> bool:
    """cmd 是否会写入公共桶 BUCKET(signal-data)。排除只读与私有桶备份命令。"""
    if not cmd:
        return False
    if cmd in _READ_ONLY_CMDS or cmd in _PRIVATE_ONLY_CMDS:
        return False
    # 其余命令(所有 upload-* 数据通道 + upload + delete + clean-data-backup)均写公共 R2
    return True


def guard_repo_default(cmd: str) -> None:
    """REPO 缺省(手动裸跑)分级闸;dispatch 层 cmd 解析后立即调用(见 docs/r2-upload-repo-guard-plan-20260822.md)。

    显式态(launchd/force_env/export.py 注入 REPO)零行为变化,信任调用方;
    只拦真正危险的「缺省 + 非白名单」组合,防旧数据盖线上。
    未列入 A/B 白名单的其余命令(含 upload-kelly-parts / C 类 11 个数据上传命令)一律 exit 3 拒绝。

    2026-10-03 export-guard L2 叠加: 本机开发树(darwin 或 ROOT 非 /home/ 前缀)拒绝写公共 R2(exit 2)。
    只堵「现有 guard 会放行」的路径(REPO 显式 / A 类 / B 类白名单 / purge-low-freq),
    原本就 exit 3 的缺省非白名单命令保持 exit 3(验证命令 2 期望语义)。云上为唯一合法写入方, 全放行。
    """
    if not _is_production_writer():
        _would_pass = (REPO_EXPLICIT or cmd in _A_CLASS or cmd in _TRADE_FALLBACK_OK
                       or cmd == "purge-low-freq")
        if _would_pass and _is_public_bucket_write(cmd):
            print(
                f"✗ 本机开发树({sys.platform} / {ROOT})禁止上传公共 R2(export-guard L2,2026-10-03):\n"
                f"  {cmd} 会写入公共桶 {BUCKET}; 仅云上(/home/ubuntu, linux)允许写公共 R2。\n"
                f"  本机如需验证隔离请用 R2_BACKUP_BUCKET=<不存在的桶名>(如 demo-nowhere)",
                file=sys.stderr,
            )
            sys.exit(2)
    if REPO_EXPLICIT:
        return                                  # 显式态:launchd/force_env/export.py,信任调用方
    if cmd in _A_CLASS:
        return
    if cmd in _TRADE_FALLBACK_OK:
        print(f"ℹ REPO 未设,{cmd} 按 design 回退 trade 树产物", file=sys.stderr)
        return
    if cmd == "purge-low-freq":
        print("⚠ REPO 未设:purge 集合按 trade 侧扫描,可能与 trade-data 有差异", file=sys.stderr)
        return
    print(
        f"✗ REPO 未设:STATIC_DIR 将回退 {ROOT}/static-site(trade 旧库快照),\n"
        f"  拒绝上传 {cmd}(防旧数据盖线上,2026-08-19 intraday 事故同类)\n"
        f"  正确跑法:REPO=/Users/linhuichen/code/trade-data python scripts/upload_r2.py {cmd}",
        file=sys.stderr,
    )
    sys.exit(3)


# ---- 防「盘中手动 upload 未带 REPO → 读 trade 侧旧库整体覆盖 R2」哨兵 (2026-08-19) ----
# 事故:agent 手动跑 `upload_r2.py upload-intraday` 未带 REPO= env,STATIC_DIR 缺省回退到
# ROOT=trade/static-site,抓走 trade 侧 8-18 旧库整体覆盖 R2,线上退回旧数据。
# 定时链路安全:launchd intraday plist 显式设 REPO=trade-data,intraday_snapshot.sh:25-28 也 export REPO,
# 故定时读 trade-data 新库正确;唯一区别是手动命令没继承 REPO → 退化成读 trade 旧库。
# 正确手动跑法(必须显式 REPO,缺省即读 trade 旧库覆盖线上):
#   REPO=/Users/linhuichen/code/trade-data python scripts/upload_r2.py upload-intraday
# 云上单仓(REPO=GIT_REPO)下 git 仓 = 唯一源树。
# #384 批4: 两根单源 —— 代码树走 pick_repo.code_root()(env GIT_REPO → 脚本祖先),
# 数据树走 pick_repo.data_root()(env REPO → 布局派生); 不再写死机器路径。
_TRADE_STATIC = str((code_root() / "static-site").resolve())
# 独立源树 trade-data(同 pick_repo.MAIN_REPO): 单仓判定须排除「trade-data 仍存在」的情况(2026-09-12 F1)
MAIN_REPO = data_root()


def _is_trade_side_dir() -> bool:
    """当前 STATIC_DIR 是否落在 trade/static-site(非 trade-data/static-site)。

    launchd 定时(REPO=trade-data)解析到 trade-data/static-site,不命中;
    手动未带 REPO 时 STATIC_DIR=ROOT=trade/static-site,命中 → 读滞后库风险。
    云上单仓(REPO==GIT_REPO)下 STATIC_DIR 与 git 仓同树, 无独立滞后镜像 → 放行(False)。
    单仓判定必须排除「独立源树 trade-data 仍存在」的情况(2026-09-12 F1):
    macOS 双仓下 REPO=GIT_REPO=trade 若 trade-data 仍在, 仍是滞后 trade 侧, 不算单仓。
    """
    repo = os.environ.get("REPO", "").strip()
    git = os.environ.get("GIT_REPO", "").strip()
    if (repo and git and Path(repo).resolve() == Path(git).resolve()
            and (MAIN_REPO.resolve() == Path(git).resolve() or not MAIN_REPO.exists())):
        return False  # 单仓: 无 trade/trade-data 之分, 不构成「滞后 trade 侧」
    s = str(STATIC_DIR.resolve() if STATIC_DIR.is_absolute() else STATIC_DIR)
    return s == _TRADE_STATIC or "/trade/static-site" in s


def _is_trading_day() -> bool:
    """复用项目 app.calendar.is_trading_day(读 data/trade_dates.txt,__file__ 定位不受 cwd 影响);
    异常(如 app 不可导入)降级为周末判断。
    真实降级路径:`python scripts/upload_r2.py` 的 sys.path[0]=scripts/,`from app.calendar` 触发
    ModuleNotFoundError(scripts/ 下无 app 包)→ caught 降级到工作日(weekday<5)判断。
    工作日⊇交易日,降级只会多拦(工作日节假日盘中误拦本就不会有对应实时 upload),安全侧保守,不构成漏拦/数据风险。
    要严格读交易日历,须以 repo 根为 sys.path 跑(如 `python scripts/upload_r2.py`,`app` 在 repo 根可直接导入)。"""
    try:
        from app.calendar import is_trading_day
        return bool(is_trading_day())
    except Exception:
        return datetime.date.today().weekday() < 5


def _is_intraday_hours() -> bool:
    """北京时区 09:30-15:30 盘中窗口。"""
    try:
        from zoneinfo import ZoneInfo
        now = datetime.datetime.now(ZoneInfo("Asia/Shanghai"))
    except Exception:
        now = datetime.datetime.now()  # 降级本地时区(本机即北京)
    hhmm = now.strftime("%H%M")
    return "0930" <= hhmm <= "1530"


def _guard_upload_intraday():
    """盘中 + 读 trade 侧 → abort,防旧库整体覆盖 R2。仅双条件同时成立才拒(盘后跑 trade 侧正常放行)。

    判别口径:①STATIC_DIR 落在 trade/static-site(非 trade-data) ②交易日盘中(09:30-15:30 北京)。
    退出码非 0,不执行上传。
    """
    if not _is_trade_side_dir():
        return
    if not (_is_trading_day() and _is_intraday_hours()):
        return
    print("⚠ 疑似读滞后库:STATIC_DIR 落在 trade 侧(非 trade-data),盘中拒绝 upload-intraday,防覆盖线上",
          file=sys.stderr)
    print("   正确手动跑法:REPO=/Users/linhuichen/code/trade-data python scripts/upload_r2.py upload-intraday",
          file=sys.stderr)
    sys.exit(2)


# ⚠ 方案4一致性兜底已废弃(2026-08-19 reviewer 返修):原想加「REPO 显式但 STATIC_DIR 源根≠REPO 拒传」
# 的独立闸(exit3),但结构上不成立:STATIC_DIR = Path(REPO or ROOT)/"static-site" 在模块加载时由 REPO
# 一次性派生,static_root==repo_root 恒成立,故「源根≠REPO」在物理上永不发生,该闸结构性不可达、无可拦截面。
# 实际拦截由上方方案2(`_guard_upload_intraday`)承担。此处只保留说明,不再实现假兜底,防后续误读为独立防护。
# 若未来有人想加「REPO 一致性校验」,须换掉「由 REPO 派生 STATIC_DIR」的既有机制(改模块级派生或运行时重解析),否则同样死锁。


def _find_env():
    """按优先级找 .env：脚本所在 ROOT/.env -> $GIT_REPO/.env -> $REPO/.env -> 默认 trade 仓库。
    背景：launchd 实际在 trade-data/（运行副本）下跑，trade-data/.env 不存在，
    需回退到 trade/.env（git 仓库，凭证源头）。"""
    candidates = [ROOT / ".env"]
    git_repo = os.environ.get("GIT_REPO")
    if git_repo:
        candidates.append(Path(git_repo) / ".env")
    # REPO/.env（trade-data/.env）含 PURGE_SECRET 等 Worker 相关凭证，
    # ROOT/.env（trade/.env）可能不含，需追加查找。
    repo = os.environ.get("REPO")
    if repo:
        candidates.append(Path(repo) / ".env")
    candidates.append(Path("/Users/linhuichen/code/trade/.env"))
    for c in candidates:
        if c.exists():
            return c
    return None


def load_env():
    envf = _find_env()
    if envf is None:
        sys.exit(f"无 .env: 尝试过 {[str(c) for c in [ROOT/'.env', Path(os.environ.get('GIT_REPO',''))/'.env'] if c]}")
    # 加载所有存在的 .env 文件（setdefault 不覆盖已设变量，后加载的只补充缺失的如 PURGE_SECRET）
    loaded_any = False
    for c in [ROOT / ".env",
              Path(os.environ.get("GIT_REPO", "")) / ".env" if os.environ.get("GIT_REPO") else None,
              Path(os.environ.get("REPO", "")) / ".env" if os.environ.get("REPO") else None,
              Path("/Users/linhuichen/code/trade/.env")]:
        if c and c.exists():
            for line in c.read_text().splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())
            loaded_any = True
    if not loaded_any:
        sys.exit(f"无 .env: 尝试过 {[str(c) for c in [ROOT/'.env'] if c]}")


load_env()
BUCKET = os.environ["R2_BUCKET"]

# ---- 第一套端点/凭据:老 CF 账号(主桶 signal-data + 老备份桶 signal-backup legacy)----
ENDPOINT = os.environ["R2_S3_ENDPOINT"]
AK = os.environ["R2_S3_ACCESS_KEY_ID"]
SK = os.environ["R2_S3_SECRET_ACCESS_KEY"]
HOST = urlparse(ENDPOINT).hostname

# ---- 第二套端点/凭据:独立新 CF 账号(#178,2026-10-05)----
# 背景:老备份桶 signal-backup 持续增长会挤爆老账号 R2 免费额度(用户原话:「为了避免未来超额
#   影响免费计划,我重新创建了一个 signal-backup2 的桶,让 backup 独立迁移出去」+「这是一个新
#   账号的 r2 所以是独立的额度」)。⇒ 备份桶迁至独立账号新桶,与主桶配额解耦。
# 路由(见 _route_bucket):目标桶 == BACKUP2_BUCKET → 用本套端点/凭据;其余(主桶/老备份桶)→ 老账号。
# #237 D①(2026-10-10):env 缺失**不再静默回退老账号**(旧行为=拿老账号凭据访问只存在于新账号的
#   signal-backup2 ⇒ 必 404 NoSuchBucket 且不可见,是 #237 静默失效的共犯)。现 `_route_bucket`
#   对该桶凭据缺失时直接抛 RuntimeError;要显式在老账号桶上工作请设 R2_BACKUP_BUCKET=signal-backup。
#   env 键名:R2_BACKUP2_ENDPOINT / R2_BACKUP2_BUCKET / R2_BACKUP2_ACCESS_KEY_ID /
#   R2_BACKUP2_SECRET_ACCESS_KEY(本机 trade/.env + 云上 trade-data/.env;.gitignore 已忽略,严禁 commit)。
BACKUP2_BUCKET = os.environ.get("R2_BACKUP2_BUCKET", "signal-backup2")
BACKUP2_ENDPOINT = os.environ.get("R2_BACKUP2_ENDPOINT", "")
BACKUP2_AK = os.environ.get("R2_BACKUP2_ACCESS_KEY_ID", "")
BACKUP2_SK = os.environ.get("R2_BACKUP2_SECRET_ACCESS_KEY", "")
BACKUP2_HOST = urlparse(BACKUP2_ENDPOINT).hostname if BACKUP2_ENDPOINT else None

# backup 用独立私有桶(不绑公开域名,解决 signal-data 公开可读隐患)。
# 今后新写默认落新桶 signal-backup2(#178 迁移:老桶 signal-backup 存量不搬,只切今后新写)。
# 注:老桶存量**部分**回收(#179 定案,2026-10-05):新老两桶已配 5 条 lifecycle 规则
# (pre-upload 7 / weekly 28 / monthly 365 / claude-backup 30 / backup 14);**不回收的仅**
# large-json/(无规则,flat 唯一副本)+ decommissioned/ + mac-backups/(刻意不配)→ 永久滞留。
# 2026-12-24 #429 D3:新桶 lifecycle 已由用户 CF 面板收紧为 backup 5 / weekly 8 / monthly 31 /
# claude-backup 维持 30 / nav 1 / pre-upload 1 天(代码保留期+1 天兜底);老桶仍为上面 10-05 原配置。
# 存量保留在原桶,是否清理由人工另议(勿信旧报告「其余前缀全无 lifecycle」的配置前快照)。
# .env 可配 R2_BACKUP_BUCKET 覆盖(测试隔离用不存在的桶名,实测 404 零污染,不 commit .env)。
BACKUP_BUCKET = os.environ.get("R2_BACKUP_BUCKET", BACKUP2_BUCKET)
PUBLIC = os.environ.get("R2_PUBLIC_DOMAIN", "").rstrip("/")
REGION = "auto"
SERVICE = "s3"

# ---- #393(2026-12-17): signal-backup2 保留策略参数集中区(单一事实源,勿在别处散写天数) ----
# 背景: 治「只进不出」无限累积。2026-12-07/12-09 用户已拍板收紧(df29520de/429e42554/cfd4bc9e5,
# 审计 /tmp/r2-backup-bucket-audit-20261207.md); #393 把散落硬编码集中到本区 + 补删除防护/告警。
# 稳态复算(#393 返修按 reviewer 2026-12-17 生产桶实测锚重写, 单份实测: pf 日备 927.9MiB /
# pf 周备 920.4 / pf 月备 882.7 / 小库月备 ~57.6 / state 17.5 MiB):
#   backup/ ≈2141-3069MiB(小库 4天 + pf 1-2份) + weekly/ 2份 ≈2324 + monthly/ 满窗 N份×~1125
#   + pre-upload/ 2天 ≈1372-2058 + claude-backup ~30 + state 14天×17.5 ≈245
#   ⇒ 满窗稳态合计(区间上端保守口径) = 7726 + N×1125 MiB。
# #395(2026-12-17 用户拍板「缩短 month」, 替代「去 weekly pf 副本」方案, 满窗确定性 ≤9GiB):
#   monthly 满窗份数 N = ceil(窗口天数/30)(月备每月一份)。候选实测账单 —— 90 天窗 N=3
#   ⇒ 10.84GiB / 60 天窗 N=2 ⇒ 9.74GiB / 45 天窗 N=2 ⇒ 9.74GiB(均超 9GiB ✗)/
#   30 天窗 N=1 ⇒ 8.64GiB ≤9GiB ✓(区间下端 ≈7.07GiB)。**30 是满足 ≤9GiB 的最大窗口**,
#   故小库月备 90→30。pf 月备窗口本就 30(1 份), 本拍板不动。
# #429 / D1+D2(2026-12-24 容量复核, 依据 docs/ops/r2-capacity-review-20261224.md):
#   ① 上面算式**漏算两个前缀**: protected-versions/ 1.15GiB + large-json/ 0.44GiB
#      ⇒ 补回后按上表口径满窗上界 = 8.64GiB + 1.59GiB = 10.23GiB(10.99GB), **已越过
#      10GB 免费线**(下限 7.07+1.59 = 8.66GiB)。这是「逼近上限」根因, 不是某天突涨。
#   ② D1 小步收紧(零备份层数据损失): pre-upload 保留 2→1 天 / state 集合 14→7 天。
#      口径说明: 保留 N 天 = 实际保留 N+1 个日期(cutoff = 今天−N, 删 < cutoff);上表
#      pre-upload「2天≈1372-2058」是 2 个日量, 而改前实际 3 个日期(≈2058-3087), 即上表
#      该项本身还偏乐观一日。按实际日期重算(保守锚 1029MiB/日):
#        改前真上界 ≈ 3069+2324+1125+3087+30+245+1631 = 11.24GiB(12.07GB);
#        D1 后 ≈ 3069+2324+1125+2058+30+123+1631 = 10.12GiB(10.86GB, 保守锚口径),
#        按当前实测日量(~0.7GB/日 pre-upload)则 ≈9.5GiB 量级。
#      ⇒ D1 后仍贴/略越免费线 ⇒ 30 天后按 D4 触发条件(峰值 >8.5GB 连续 2 天, 或月净增
#      >0.4GB)决定第二级(large-json 迁老桶 −0.47GB 等)。数字均为算式推演, 非实测。
R2_BACKUP_KEEP_DAYS = 4          # backup/ 小库日备(sentiment/etf_national_team/stock_daily/sim_trade)
R2_BACKUP_WEEKLY_DAYS = 7       # weekly/ 周备(小库)
R2_BACKUP_MONTHLY_DAYS = 30    # monthly/ 月备(小库; 2026-12-17 #395 用户拍板由 90 缩短, 满窗 3份→1份)
R2_STATE_CAPTURE_KEEP_DAYS = 7   # backup/state_*.tar.gz 状态集合(2026-12-24 #429 D1 由 14 收紧为 7)
# public_fund 大库(0.94GB/份)分层覆盖: 日备 1 天(2026-12-09 由 2 收紧)/周备 7/月备 30。
# backup_db/ 是 multipart staging 前缀(跨晚续传, 不按日期轮换), 不参与分层清理;
# 成功路径(日 key 落地+proof 复核通过)后即 DELETE staging, 失败/中止保留供续传
# (生命周期详见 _PFDB_STAGING_KEY 注)。
_PUBLIC_FUND_RETENTION_DAYS = {
    "backup/": {"public_fund": 1},
    "weekly/": {"public_fund": 7},
    "monthly/": {"public_fund": 30},
}
# 删除安全阈值(#393 约束5): 单轮 prune 待删 key 数超上限 → 告警并中止本轮删除(人工复核),
# 防规则配错/解析错把整层误删。**按层配置**(F1 返修: reviewer 2026-12-17 生产桶实测 pre-upload
# 日滑出 3834(12-15)/4244(12-16) 个, 与 backup 等层量级完全不同, 单一 500 会把 pre-upload
# 正常清理每轮误中止+告警轰炸+「只进不出」复发):
#   - 缺省 500: backup//weekly//monthly//state_* 各层实测日滑出 0-6 个/天, 余量 80 倍+;
#   - pre-upload/ 6000: 实测日峰值 4244 × 1.4(留 40% 余量)。若告警持续响即日滑出逼近上限,
#     届时按实测再校。
R2_PRUNE_MAX_DELETE_PER_ROUND = 500
R2_PRUNE_MAX_DELETE_PER_LAYER = {
    "pre-upload/": 6000,
}
# pre-upload/ 前缀保留天数(export-guard L5 覆盖前备份, 过期按天 prune 防无限增长);
# 2026-12-07 用户拍板由 7 天收紧为 2 天; 2026-12-24 #429 D1 再 2→1 天(容量复核
# docs/ops/r2-capacity-review-20261224.md, 回收 ≈0.72GB)。原定义在 _prune_pre_upload 旁,
# #393 移入本参数区。保留 1 天 = 实际保留 2 个日期(今天 + 昨天)。
_PREUPLOAD_RETENTION_DAYS = 1


# R2 上传 HTTP 连接超时(秒):默认 30(本机带宽快够用);云上跨境上传带宽 ~1.2-1.6Mbps,
# >7MB 大文件(凯利交易明细 74.7MB/累积净值 18.5MB 等)必超时失败,云上 systemd 设
# R2_UPLOAD_HTTP_TIMEOUT=600。env 缺失/空 -> 30(向后兼容)。
# 命名注意:deploy.sh 已无同名 shell 变量 R2_UPLOAD_TIMEOUT(2026-09-24 round6 移除,现 run_r2_upload
# 超时 = 通道显式值 / 按字节估算 / 回退基线固定 900s),python 侧用 R2_UPLOAD_HTTP_TIMEOUT 区分语义
# (HTTP 连接超时),防 env 同名连锁。
try:
    R2_UPLOAD_HTTP_TIMEOUT = int(os.environ.get("R2_UPLOAD_HTTP_TIMEOUT") or "30")
except ValueError:
    # 非法值(如 "600s"/"abc")回退默认 30,不崩在 import(云上手写 env 写错不全线停摆)
    R2_UPLOAD_HTTP_TIMEOUT = 30

# ---- 内层工作预算(#364, 2026-10-30):让 R2_UPLOAD_WORK_TIMEOUT 真的存在 ----
# 病灶(10-29 实测): turnover_backfill.sh 传了 R2_UPLOAD_WORK_TIMEOUT, 但本脚本从不读它 ⇒
#   「900s 工作预算」只是名义值; 单文件最坏路径 = 5 次重试 × 600s + 15s 退避 = 3015s > 外层
#   run_to 2760s ⇒ **外层必先杀、python 来不及打失败日志**, 日志 43 分钟黑屏(结构性倒挂)。
# 语义(严格按任务书):
#   - env R2_UPLOAD_WORK_TIMEOUT = 秒(整数); 未设 / 空 / 0 / 非数字 ⇒ **禁用**, 行为与改前逐字节一致
#     (其余通道 + 所有其它调用方零影响)。
#   - 计时起点 = R2 上传锁**拿到之后**(等锁由 R2_UPLOAD_LOCK_TIMEOUT 管, 不占工作预算);
#     覆盖 = 该通道整轮(备份阶段 + 主上传段), 不含进程启动/参数解析/锁等待。
#   - 到期 ⇒ 打一行可 grep 日志 + exit 124(与外层 timeout 同码), 且**不写** _state.json
#     (marker / checkpoint 保留, 下轮可续传)。
# 三个拦截点(缺一即倒挂未根治): a) 单请求 socket 超时取 min(配置, 剩余); b) 重试门(attempt 前 +
#   退避前); c) 文件间门(备份循环 / 主上传每个文件开始前)。
_WORK_DEADLINE = None      # time.monotonic() 截止时刻; None = 未启用(行为逐字节不变)
_WORK_BUDGET_S = 0         # 预算秒数(日志用)
_WORK_LABEL = ""           # 通道标签(日志用)
_WORK_EXPIRED = False      # 到期日志只打一行(多线程并发到期去重)
_WORK_LOCK = threading.Lock()


class WorkBudgetExceeded(SystemExit):
    """内层工作预算到期。

    故意继承 SystemExit 而非 Exception: ①退出码 124 直接生效(与外层 timeout 同码, 监控认得);
    ②不会被沿线各处 `except Exception` 当成「普通失败重试」吞掉后继续跑(任务书硬要求 4)。
    """

    def __init__(self, msg=""):
        super().__init__(124)
        self.msg = msg

    def __str__(self):
        return self.msg or "R2 工作预算到期"


def _work_budget_begin(label=""):
    """锁后启动内层工作预算。未设/空/0/非数字 ⇒ 禁用(不打日志、不改任何行为)。"""
    global _WORK_DEADLINE, _WORK_BUDGET_S, _WORK_LABEL, _WORK_EXPIRED
    # 幂等: 每次 begin 先归零(生产进程只调一次; 测试/嵌套调用时避免上一轮 deadline 残留)
    _WORK_DEADLINE = None
    _WORK_BUDGET_S = 0
    _WORK_LABEL = label or ""
    _WORK_EXPIRED = False
    raw = (os.environ.get("R2_UPLOAD_WORK_TIMEOUT") or "").strip()
    try:
        budget = int(raw)
    except ValueError:
        budget = 0
    if budget <= 0:
        return
    _WORK_BUDGET_S = budget
    _WORK_LABEL = label or ""
    _WORK_DEADLINE = time.monotonic() + budget
    print(f"[{_WORK_LABEL}] R2 工作预算: {budget}s(内层,等锁后开始计时)", flush=True)


def _remaining_work():
    """剩余工作预算秒数; 未启用返回 None。"""
    if _WORK_DEADLINE is None:
        return None
    return _WORK_DEADLINE - time.monotonic()


def _effective_request_timeout(request_timeout=None):
    """单请求有效超时: min(配置值, 剩余工作预算, request_timeout)。

    - 未启用预算且未给 request_timeout ⇒ 配置值(逐字不变);
    - request_timeout(2026-12-03 P0-B): 调用方专用上限(如 multipart 分片 120s), 只会更短不会更长。
    """
    rem = _remaining_work()
    if rem is None:
        eff = R2_UPLOAD_HTTP_TIMEOUT
    else:
        eff = max(0.001, min(R2_UPLOAD_HTTP_TIMEOUT, max(1, int(rem)), rem))
    if request_timeout is not None:
        eff = min(eff, max(0.001, float(request_timeout)))
    return eff


def _work_budget_check(where=""):
    """拦截点统一门: 剩余 ≤ 0 ⇒ 打一行到期日志(仅一次)并抛 WorkBudgetExceeded。"""
    global _WORK_EXPIRED
    rem = _remaining_work()
    if rem is None or rem > 0:
        return
    with _WORK_LOCK:
        if not _WORK_EXPIRED:
            _WORK_EXPIRED = True
            print(f"[{_WORK_LABEL}] ⚠ 工作预算 {_WORK_BUDGET_S}s 到期(内层,非外层 timeout),"
                  f"本轮中止;marker/断点续传进度保留", flush=True)
    raise WorkBudgetExceeded(f"工作预算 {_WORK_BUDGET_S}s 到期(门={where})")


def _work_sleep(wait):
    """退避 sleep: 启用预算时不超过剩余预算(睡完由下一轮 attempt 前的门中止, 不越过预算)。"""
    rem = _remaining_work()
    if rem is not None:
        wait = max(0.0, min(wait, rem))
    if wait > 0:
        time.sleep(wait)


def _work_budget_reopen(seconds, label="reopen"):
    """主发布完成后为独立补传阶段重开一段有界工作预算(2026-11-30 overfit 脱钩)。

    只由 overfit delivery worker 在主对象发布+公开核验成功后调用: 该阶段失败不改变主
    rc, 因此重开预算不得越过外层 subprocess 墙钟 —— 调用方用 `min(补传上限, 剩余+90s)`,
    其中 90s < publish_overfit 留给父进程的 120s 余量。未启用预算(deadline=None)时 no-op。
    """
    global _WORK_DEADLINE, _WORK_BUDGET_S, _WORK_EXPIRED
    seconds = int(seconds)
    if _WORK_DEADLINE is None or seconds <= 0:
        return False
    _WORK_DEADLINE = time.monotonic() + seconds
    _WORK_BUDGET_S += seconds
    _WORK_EXPIRED = False
    print(f"[{_WORK_LABEL}] 独立补传预算 {seconds}s(主发布已完成, 补传失败不改变 rc)", flush=True)
    return True

# TLS 证书 CA 束按序探测(2026-11-15 F3 生产 P1 根治):
#   原实现只认 macOS 的 /etc/ssl/cert.pem, 云上 Ubuntu 22.04 无该文件 ⇒ 退
#   ssl._create_unverified_context() = **生产上传链实际未校验证书**。现改为
#   certifi → 系统 CA 路径按序探测, 全缺 ⇒ 抛错 fail-closed(绝不再退 unverified)。
#   云上只读核对(2026-11-15): venv python 3.11.15 有 certifi
#   (/home/ubuntu/code/trade-data/.venv/.../certifi/cacert.pem, 240216B, 存在);
#   系统 /etc/ssl/certs/ca-certificates.crt 存在(182140B), /etc/ssl/cert.pem 与
#   /etc/pki/tls/certs/ca-bundle.crt 缺失 ⇒ 第 1 顺位 certifi 命中, 不阻断上传。
_CA_CANDIDATES = (
    "/etc/ssl/cert.pem",                   # macOS / 部分发行版
    "/etc/ssl/certs/ca-certificates.crt",  # Debian/Ubuntu(云上实测有)
    "/etc/pki/tls/certs/ca-bundle.crt",    # RHEL/CentOS
)


def _resolve_ca_bundle(candidates=None, exists=None) -> str:
    """按序探测 CA 束并返回路径; 全缺 ⇒ RuntimeError(fail-closed, 禁 unverified)。

    ``candidates``/``exists`` 为测试接缝(F3 四组可用性组合用例注入)。
    """
    candidates = _CA_CANDIDATES if candidates is None else tuple(candidates)
    exists = (lambda p: Path(p).exists()) if exists is None else exists
    try:
        import certifi
        certifi_ca = certifi.where()
    except (ImportError, OSError):
        certifi_ca = None
    if certifi_ca and exists(certifi_ca):
        return certifi_ca
    for cand in candidates:
        if exists(cand):
            return cand
    raise RuntimeError(
        "upload_r2: 找不到任何 TLS CA 束(certifi / " + " / ".join(candidates)
        + ") ⇒ 拒绝以未校验证书方式连接(fail-closed)。请安装 certifi 或补齐系统 CA。")


def _make_tls_context(ca_file: str) -> ssl.SSLContext:
    """由 CA 束构造校验开启的上下文(单点构造, 测试断言 CERT_REQUIRED)。"""
    return ssl.create_default_context(cafile=ca_file)


_CTX = _make_tls_context(_resolve_ca_bundle())

# ---- keep-alive 连接复用 (2026-09-21 R2 上传失败根治: verify-r2 周日全量对账 ~3万 key 逐个 HEAD,
# 每个 HEAD 新建 HTTPSConnection 跨境握手 ~1s 结构性超时; 同一连接复用连续 HEAD 省 60%+ 对账时间)。
# 线程局部**按 host 分桶**复用(#178 跨账号:老/新账号 host 不同,不能共用一个连接,否则会把
# 新账号桶的请求复用到老账号连接上 → 签名/路由错乱)。ThreadPoolExecutor worker 线程内同 host
# 连续请求复用, 连接失效自动重建。
_KA_TLS = threading.local()


def _get_keepalive_conn(host, request_timeout=None):
    """取线程本地 keep-alive 连接。

    P0-B(2026-12-03): 按 (host, request_timeout) 分桶 —— multipart 分片的 120s 短超时连接
    绝不混用到大单文件 PUT(600s)的请求上; request_timeout=None 时桶键仍是纯 host(旧行为逐字不变)。
    """
    conns = getattr(_KA_TLS, "conns", None)
    if conns is None:
        conns = {}
        _KA_TLS.conns = conns
    key = host if request_timeout is None else f"{host}|{request_timeout}"
    conn = conns.get(key)
    if conn is None:
        conn = http.client.HTTPSConnection(
            host, timeout=_effective_request_timeout(request_timeout), context=_CTX)
        conns[key] = conn
    return conn


def _set_conn_timeout(conn, request_timeout=None):
    """复用连接时把 socket 超时刷成「当前有效超时」(#364 拦截点 a + 2026-12-03 P0-B)。

    未启用工作预算且无 request_timeout ⇒ 直接返回(不碰任何既有连接, 行为逐字不变);
    否则 socket 超时 = min(配置, 剩余预算, request_timeout): 预算让「只剩 40s 时还在等 600s
    停滞」被打断; request_timeout 让 multipart 分片卡死按 120s(而不是 600s)判定。
    """
    if _WORK_DEADLINE is None and request_timeout is None:
        return
    sock = getattr(conn, "sock", None)
    if sock is not None:
        try:
            sock.settimeout(_effective_request_timeout(request_timeout))
        except OSError:
            pass


def _drop_keepalive_conn(host):
    """丢弃该 host 的全部 keep-alive 连接(含按 request_timeout 分桶的分片专用连接)。"""
    conns = getattr(_KA_TLS, "conns", None)
    if conns is None:
        return
    keys = [k for k in list(conns) if k == host or str(k).startswith(f"{host}|")]
    for key in keys:
        conn = conns.pop(key, None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


# ---- multipart 大文件上传 (2026-09-21 R2 上传失败根治: >阈值单文件走 create-multipart-upload →
# 并行 upload-part → complete, 消除「单 PUT 卡 600s 超时重试 5 次」放大器)。
# 阈值/分片大小调研 R2 官方文档: multipart 分片 5MiB-5GiB, 最多 10000 片, >100MB 建议 multipart
# (单 PUT 上限 5GiB 但 `~100MB 以内建议单 PUT`)。本脚本按类别下发, 跨 1.1GB 全量周末大关,
# 取阈值 100MB、分片默认 64MiB(>5MiB 合法且单请求时长<看门狗/HTTP 超时至少 8:1 余量)。
_MULTIPART_THRESHOLD = 100 * 1024 * 1024      # 100MB
_MULTIPART_PART_SIZE = 64 * 1024 * 1024       # 64MiB/片
_MULTIPART_MAX_PARTS = 10000                   # R2 官方上限
_MULTIPART_WORKERS = 4                         # 分片并发(连接数适度, 与既有 8 线程区分防止叠加过多连接)

# multipart 分片专用 socket 超时(秒, 2026-12-03 P0-B):
# 病灶: 云上 R2_UPLOAD_HTTP_TIMEOUT=600 对「大单文件单 PUT」是必要的(74MB 慢链要几分钟),
#   但同一值套到 64MiB 分片上 ⇒ 单分片卡死要 600s × 5 次重试 ≈ 50 分钟(12-02 part 1 实证),
#   一个坏分片就吃光整晚备份窗口。socket timeout 是「单次 send/recv 无进展」超时, 不是总时长,
#   正常有进度的慢传不受影响 ⇒ 分片用 120s 足够判定真卡死, 又给慢链路留足余量。
# 可配置: R2_UPLOAD_PART_TIMEOUT 秒; 未设 ⇒ 120; 0/负数 ⇒ 关闭分片专用超时(沿用全局)。
# 永远不超过全局 R2_UPLOAD_HTTP_TIMEOUT(本机默认 30 ⇒ 取 30, 行为不放大)。
_MULTIPART_PART_TIMEOUT_DEFAULT = 120


def _multipart_part_timeout():
    """multipart 分片单请求超时(秒); None = 沿用全局 R2_UPLOAD_HTTP_TIMEOUT。"""
    raw = (os.environ.get("R2_UPLOAD_PART_TIMEOUT") or "").strip()
    if not raw:
        val = _MULTIPART_PART_TIMEOUT_DEFAULT
    else:
        try:
            val = int(raw)
        except ValueError:
            val = _MULTIPART_PART_TIMEOUT_DEFAULT
    if val <= 0:
        return None
    return min(val, R2_UPLOAD_HTTP_TIMEOUT)


def _multipart_part_sizes(total):
    """按 64MiB 目标切片的实际各片字节数列表(片数 = ceil(total/64MiB))。

    A1 返修(2026-09-21 reviewer): 总大小 > 10000×64MiB(~640GiB)时 parts 被 cap 到 _MULTIPART_MAX_PARTS,
    原实现 cap 后循环切完不校验 rem, 切片和 < 文件大小 → complete 成功却静默截尾。现在循环后若 rem>0
    显式抛错(调用方 _upload_one 捕到按失败返回, 不静默传半个文件)。
    """
    import math
    parts = max(1, math.ceil(total / _MULTIPART_PART_SIZE))
    parts = min(parts, _MULTIPART_MAX_PARTS)
    sizes = []
    rem = total
    for _ in range(parts):
        sz = min(_MULTIPART_PART_SIZE, rem)
        sizes.append(sz)
        rem -= sz
    if rem > 0:
        raise ValueError(
            f"multipart 超 R2 上限: total={total} bytes 需 {math.ceil(total / _MULTIPART_PART_SIZE)} 片 "
            f"> _MULTIPART_MAX_PARTS={_MULTIPART_MAX_PARTS}, 无法完整分片, abort")
    return sizes


def _hmac(key_bytes, msg):
    return hmac.new(key_bytes, msg.encode("utf-8"), hashlib.sha256).digest()


def _hmac_hex(key_bytes, msg):
    return hmac.new(key_bytes, msg.encode("utf-8"), hashlib.sha256).hexdigest()


def signing_key(date_stamp, sk=SK):
    k = _hmac(("AWS4" + sk).encode("utf-8"), date_stamp)
    k = _hmac(k, REGION)
    k = _hmac(k, SERVICE)
    k = _hmac(k, "aws4_request")
    return k


def _route_bucket(bucket):
    """按目标桶返回 (host, access_key_id, secret_key) —— 跨账号路由(#178, 2026-10-05)。

    备份桶已迁至独立新 CF 账号:目标桶名 == BACKUP2_BUCKET(signal-backup2) 且新账号端点已配置时,
    用 BACKUP2_* 端点/凭据(独立免费额度);其余(主桶 signal-data、老备份桶 signal-backup legacy)
    用老账号端点/凭据。bucket=None 时(未显式指定)按默认主桶 BUCKET 判定。

    D① fail-loud(#237, 2026-10-10):**BACKUP2_BUCKET 的凭据缺失时直接抛错,不再静默回退老账号**。
    旧行为(回退老账号)对该桶是「炸弹」:signal-backup2 只存在于新账号,拿老账号端点/凭据去访问
    = 必然 404 NoSuchBucket,且形态与「桶不存在」不可区分 ⇒ 静默失败不可见(正是 10-05~10-09
    pre-upload 护栏零备份的隐蔽条件之一,见 docs/ops/preupload-copy-rootcause-20261008.md §3.2)。
    老账号桶(主桶 / legacy 老备份桶)保持原回退语义(默认端点),不受影响。
    """
    bkt = bucket or BUCKET
    if bkt == BACKUP2_BUCKET:
        if not (BACKUP2_HOST and BACKUP2_AK and BACKUP2_SK):
            raise RuntimeError(
                f"备份桶 {BACKUP2_BUCKET} 的独立账号凭据缺失(R2_BACKUP2_ENDPOINT/"
                f"R2_BACKUP2_ACCESS_KEY_ID/R2_BACKUP2_SECRET_ACCESS_KEY 未配置)。"
                f"拒绝静默回退老账号(回退 = 必然 404 NoSuchBucket 且不可见,#237 D①)。"
                f"如确需在老账号桶上工作,请显式设 R2_BACKUP_BUCKET=signal-backup。")
        return BACKUP2_HOST, BACKUP2_AK, BACKUP2_SK
    return HOST, AK, SK


_CONTENT_TYPE_MAP = {
    ".html": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".xml": "application/rss+xml; charset=utf-8",
    ".gz": "application/gzip",
    ".mp3": "audio/mpeg",  # edge-tts AI预测语音播报(docs/ai-predict/ai-predict-tts-plan.md)
}


def _sigv4_canonical_query(query):
    """S3 SigV4 canonical query 规范化：参数按名升序 + 名/值归一化为恰好一次 URI 编码。

    实测(#126, 2026-09-30): 多参数 list 请求 `list-type=2&prefix=...&max-keys=1000` 未按字母序
    → 403 SignatureDoesNotMatch(R2 服务端按「decode→re-encode→按名排序」重建 canonical query,
    与签名侧未排序的字符串比对失败); 按字母序 + 值恰好一次编码后 200(对照实验:
    canonical/URI 同用「已编码+排序」→200; 值裸 `/` 未编码 →403; canonical 与 URI 编码不一致 →403)。

    处理策略 = unquote→quote 归一化: 对调用方已 quote 的值(prefix/continuation-token 等)与裸值
    都归一成「恰好一次编码」, 防二次 % 转义(实际请求 URI 与签名侧都用归一化后的 query, 保持一致)。
    R2 多参数请求只出现在 ListObjectsV2(list-type/max-keys/continuation-token/prefix)与
    multipart(uploads/partNumber/uploadId)。"""
    if not query:
        return ""
    params = []
    for pair in query.split("&"):
        if not pair:
            continue
        name, _, value = pair.partition("=")
        params.append((name, value))
    norm = [(quote(unquote(name), safe=""), quote(unquote(value), safe="")) for name, value in params]
    norm.sort(key=lambda kv: (kv[0], kv[1]))
    return "&".join(f"{k}={v}" for k, v in norm)


# ---- 大文件单 PUT 传输进度 (#180, 2026-10-05) ----
# 背景: >_MULTIPART_THRESHOLD(100MB) 走 multipart, 但其下的大文件(实测 signal_kelly_trades.json
# 82.3MiB / _sdc 83.5MiB)走**单 PUT**——单个 HTTP 请求把整包 body 一次交给 socket, **中途零日志输出**。
# 看门狗(#174, 2026-10-05)主判据=「日志 mtime 超 R2_UPLOAD_STALL_SECS 无输出即判停滞 kill」
# (#217② 2026-10-06: 该值由 300s 抬到默认 900s, 见 r2_upload_async.sh);该大文件实测吞吐
# 326-390KB/s 需 211-253s, 旧 300s 阈值仅 47-89s 余量(带宽退化 <~287KB/s 即被误杀) → data-large 通道
# 死循环复发(reviewer 审 9faf92d8e §④ 回归风险)。修法 = 上传阶段按字节流动打进度行, 消掉静默窗口。
#
# 为什么是「以字节流动为准」而非定时心跳: _ProgressBody 的 read() 只被 http.client 的
# send 循环调用(cls.send: while read(8192) -> sock.sendall), 因此
#   ① 只要字节在真实流动(哪怕很慢), read() 就被调用 → 按 step 字节 / max_interval 秒打点 → 判据放行;
#   ② 网络真停滞/黑洞时 sock.sendall 阻塞, read() 不被调用 → 不打点 → 停滞判据仍能正确 kill。
# 即「健康的慢」被放行、「真卡住」仍被 kill, 不削弱故障检测(对齐业界 IO-idle 判据精神, 见
# memory batch-upload-arch-industry-refs)。
# 进度行尾带 (NB) 增量字节: 看门狗**低速判据**按日志里所有 (NB) 求和看增量; 大文件在飞期间完成行
# 不产生(旧遗漏), 低速判据会误判「字节不涨」→ 也误杀。带上真实增量字节后, 健康慢传的增速会被
# 正确计入。**所有进度行(主上传 PUT / 备份 PUT / 备份 GET 下载)统一带 (NB)**, 不再区分「备份不带」:
# turnover 链的低速判据按批次文件数门控(<=10 个文件时不启用, 见 r2_upload_async.sh), 备份段本就
# 不在该判据管辖内, 带了也不会掩盖备份停滞; 而日志里统一格式便于人工/脚本按同一正则对账。
# GET 下载进度行与 PUT 共用 _PROGRESS_PUT_MIN/STEP/MAX_INTERVAL 三个阈值(见 _read_with_progress)。
_PROGRESS_PUT_MIN = 8 * 1024 * 1024        # 单次传输(PUT 请求体 / GET 响应体)>= 8MiB 才打进度(小文件秒级完成, 打了是噪音)
_PROGRESS_PUT_STEP = 4 * 1024 * 1024       # 每累计 4MiB 打一行
_PROGRESS_PUT_MAX_INTERVAL = 60            # 或每 60s 至少一行(极慢链路上 4MiB 间隔可能 >停滞阈值, 兜一道时间上限)


class _ProgressBody:
    """file-like 请求体包装: 从 bytes 按块吐出, 边吐边按「字节增量」打进度行。

    仅用于大文件**单 PUT**(见 s3_request progress_label)。http.client 检测到 body 有 read()
    时走 `send()` 的 read(8192)->sock.sendall 循环(需显式 Content-Length, 否则退化 chunked,
    SigV4 会失配), 故本类 read() 的调用节奏 == 字节真实交给 socket 的节奏。
    """

    def __init__(self, data, label, step=_PROGRESS_PUT_STEP, max_interval=_PROGRESS_PUT_MAX_INTERVAL, conn=None,
                 request_timeout=None):
        self._conn = conn
        self._request_timeout = request_timeout   # 分片专用超时(P0-B), 每块刷新连接超时时保持它
        self._buf = io.BytesIO(data)
        self._label = label
        self._total = len(data)
        self._step = step
        self._max_interval = max_interval
        self._sent = 0
        self._mark = 0          # 上次打点时的已传字节
        self._mark_t = time.monotonic()

    def read(self, n=-1):
        _work_budget_check("upload-chunk")
        if self._conn is not None:
            _set_conn_timeout(self._conn, self._request_timeout)
        chunk = self._buf.read(n)
        if chunk:
            self._sent += len(chunk)
            now = time.monotonic()
            if (self._sent - self._mark >= self._step
                    or now - self._mark_t >= self._max_interval):
                delta = self._sent - self._mark
                self._mark = self._sent
                self._mark_t = now
                # 单次 write(不带 print 的多段写)避免多线程进度行交错; 结尾换行触发行缓冲 flush。
                sys.stdout.write(
                    f"[{self._label}] ↑ 上传中 {self._sent / 1048576:.1f}/{self._total / 1048576:.1f} MiB "
                    f"({delta}B)\n")
                sys.stdout.flush()
        return chunk


def _read_with_progress(resp, label, conn=None):
    """GET 响应体分块读 + 进度行(#364 S3, 2026-10-30)。

    病灶: 备份段 `GET`(老账号源 → 新账号备份桶中转)此前是 `resp.read()` 一次性读完整包,
    85MB 级 key 在 51KB/s 这类退化链路上能静默 ~28 分钟(黑屏)— PUT 侧已修, GET 侧同病未治。
    语义与 `_ProgressBody` 对称: 只在①有 progress_label ②Content-Length ≥ _PROGRESS_PUT_MIN
    时启用(小文件零新增日志); 按「累计字节 / 时间」双阈值打点, 真停滞时不打点(看门狗判据不削弱)。
    返回值与 `resp.read()` 逐字节一致(等价于读完整个 body)。
    """
    raw_len = resp.getheader("Content-Length")
    try:
        total = int(raw_len) if raw_len is not None else -1
    except (TypeError, ValueError):
        total = -1
    if total < _PROGRESS_PUT_MIN and _WORK_DEADLINE is None:
        return resp.read()
    chunks = []
    got = 0
    mark = 0
    mark_t = time.monotonic()
    while True:
        _work_budget_check("download-chunk")
        if conn is not None:
            _set_conn_timeout(conn)
        # 预算启用时 read1 最多一次底层读取，避免慢速持续流量一直等满 n。
        reader = getattr(resp, "read1", resp.read) if _WORK_DEADLINE is not None else resp.read
        chunk = reader(64 * 1024 if _WORK_DEADLINE is not None else 1024 * 1024)
        if not chunk:
            break
        chunks.append(chunk)
        got += len(chunk)
        now = time.monotonic()
        if (label and total >= _PROGRESS_PUT_MIN and
                (got - mark >= _PROGRESS_PUT_STEP or now - mark_t >= _PROGRESS_PUT_MAX_INTERVAL)):
            delta = got - mark
            mark = got
            mark_t = now
            sys.stdout.write(
                f"[{label}] ↓ 下载中 {got / 1048576:.1f}/{total / 1048576:.1f} MiB ({delta}B)\n")
            sys.stdout.flush()
    body = b"".join(chunks)
    if _WORK_DEADLINE is not None and total >= 0 and len(body) != total:
        raise http.client.IncompleteRead(body)
    return body


def s3_request(method, key, payload=b"", query="", bucket=None, content_type=None, with_headers=False, keep_alive=False, extra_headers=None, progress_label=None):
    """path-style: /BUCKET/key, host = endpoint host。bucket=None 用默认 BUCKET。

    带连接超时(R2_UPLOAD_HTTP_TIMEOUT 秒,默认 30s)+ 重试(5 次,SSL/连接错退避 1s/2s/4s/8s),防 R2 偶发断连致脚本挂死。
    content_type=None 时按 key 扩展名推断(_CONTENT_TYPE_MAP),未知扩展名回退 application/octet-stream。
    with_headers=True: 返回 (status, data, resp_headers_dict)(upload-part 取 ETag 用)。
    keep_alive=True: 复用线程本地 HTTPSConnection(连续 HEAD/PUT 对账省跨境握手, 2026-09-21 R2 根治);
      失败/5xx 自动丢弃重建, 不影响正确性。
    query 多参数时自动按名排序(_sigv4_canonical_query)——R2 服务端对多参数 list/multipart 请求要求
      canonical query 按名升序, 未排序 403(#126); 签名与实际请求 URI 都用规范化后的 query, 保证一致。
    extra_headers(2026-10-03 export-guard L5): 自定义附加请求头(如 COPY 的 x-amz-copy-source),
      随 headers 一起进 SigV4 签名与 signed-headers; 用于需自定义头的 S3 操作。
      #237(2026-10-10)后覆盖前备份改客户端中转(GET+PUT), L5 不再用本参数(跨账号 COPY 在 R2 恒 404,
      见 _backup_overwritten_keys docstring); 2026-10-27 起**同桶同账号**的周备份复制复用本参数
      (_maybe_upload_weekly_file), 是本参数唯一活的调用方。
    progress_label(2026-10-05 #180): 非 None 且 payload>=_PROGRESS_PUT_MIN 时用 _ProgressBody 作请求体 +
      显式带 Content-Length(否则 http.client 退化 chunked 致 SigV4 失配), 上传中按字节打进度行,
      消掉「大文件单 PUT 全程零日志 → 看门狗停滞判据误杀」回归(治 data-large 死循环复发)。
      进度只在字节真实流动时打点, 真停滞(socket 阻塞)仍无输出 → 检测能力不削弱。
      2026-10-30(#364 S3) 起 GET 也认这个参数: 非 None 时响应体改分块读(_read_with_progress),
      Content-Length >= _PROGRESS_PUT_MIN 才按「[label] ↓ 下载中 x/y MiB (NB)」打点。
    """
    # #441(2026-12-25 dry-run 假演练修复): 统一上传出口的 --dry-run 短路。
    # 病史: __main__ 把 --dry-run 列进 _DRY_RUN_CONSUMERS 白名单后即从 argv 移除标志、置 _DRY_RUN=True,
    # 但 _upload_glob / s3_request / purge_cache 均无 _DRY_RUN 分支 ⇒ upload-offshore-fund /
    # upload-fund-score(#438 又扩到 fund_score/ + data/ 两前缀)在 --dry-run 下仍真写生产桶。
    # 此处在**唯一写出口**对写方法(PUT/DELETE/POST)短路: 只打印将要执行的动作(argv=method/key/bucket),
    # 返回成功, 零网络写。读(GET/HEAD)不短路 —— dry-run 允许读, 且 multipart 分片读/对账依赖真实响应。
    # 非白名单命令永远不会 _DRY_RUN=True(__main__ 白名单外传 --dry-run 硬报错), 行为不受影响。
    # globals().get(默认 False) 而非裸 _DRY_RUN: 兼容 ast 抽函数在受限命名空间 exec 的既有源码测试。
    if globals().get("_DRY_RUN", False) and method in ("PUT", "DELETE", "POST"):
        print(f"[dry-run] 将 {method} {bucket or BUCKET}/{key}"
              + (f"?{query}" if query else ""), file=sys.stderr)
        return (200, b"", {}) if with_headers else (200, b"")
    if content_type is None:
        ext = os.path.splitext(key)[1].lower()
        content_type = _CONTENT_TYPE_MAP.get(ext, "application/octet-stream")
    # P0-B(2026-12-03): 仅 multipart 分片(upload-part 的 query 必含 partNumber)用分片专用短超时;
    # 大单文件 PUT 保持全局 R2_UPLOAD_HTTP_TIMEOUT(云上 600s)。按 query 判定 = 调用点无需新增参数,
    # 既有测试/替身签名零改动。
    request_timeout = _multipart_part_timeout() if "partNumber=" in (query or "") else None
    bkt = bucket or BUCKET
    host, ak, sk = _route_bucket(bkt)   # #178: 按目标桶选端点/凭据(备份桶→独立新账号)
    # 条件提交只发一次；连接断开/5xx 交 write-id 确认层处理，不能隐藏重试结果。
    conditional_commit = any(name.lower() in (
        "if-match", "if-none-match", "if-modified-since", "if-unmodified-since")
        for name in (extra_headers or {})) and (
        (method == "PUT" and not query) or (method == "POST" and "uploadId=" in query))
    attempts = 1 if conditional_commit else 5
    last_exc = None
    for attempt in range(attempts):
        conn = None
        # #364 拦截点 b(第 1 道): 每次 attempt 开始前查剩余预算 —— 剩 0 不再开新请求/新重试。
        _work_budget_check("s3_request-attempt")
        try:
            now = datetime.datetime.utcnow()
            amz_date = now.strftime("%Y%m%dT%H%M%SZ")
            date_stamp = now.strftime("%Y%m%d")
            payload_hash = hashlib.sha256(payload).hexdigest()

            path = f"/{bkt}"
            if key:
                path += "/" + quote(key, safe="/")

            headers = {
                "host": host,
                "x-amz-date": amz_date,
                "x-amz-content-sha256": payload_hash,
            }
            if extra_headers:
                headers.update(extra_headers)
            if method in ("PUT", "POST"):
                headers["content-type"] = content_type
            # #180: 大文件单 PUT 打进度。必须显式 Content-Length(file-like body 否则 http.client
            # 退化 chunked 致 SigV4 失配)。加在签名前 -> 进 SignedHeaders, 与实际请求头一致。
            _use_progress = (progress_label is not None and method in ("PUT", "POST")
                             and len(payload) >= _PROGRESS_PUT_MIN) or (
                _WORK_DEADLINE is not None and method in ("PUT", "POST"))
            if _use_progress:
                headers["content-length"] = str(len(payload))

            sorted_items = sorted(headers.items(), key=lambda x: x[0])
            canonical_headers = "".join(f"{k}:{v.strip()}\n" for k, v in sorted_items)
            signed_headers = ";".join(k for k, _ in sorted_items)

            # #126: 多参数 query 必须按名排序后才进 canonical request(SigV4 规范 + R2 实测 403→200)。
            # 规范化后的 query 同时用于签名与实际请求 URI, 保证服务端重建一致。
            canonical_query = _sigv4_canonical_query(query)
            canonical_request = "\n".join([
                method, path, canonical_query, canonical_headers, signed_headers, payload_hash,
            ])

            scope = f"{date_stamp}/{REGION}/{SERVICE}/aws4_request"
            string_to_sign = "\n".join([
                "AWS4-HMAC-SHA256", amz_date, scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            ])

            signature = _hmac_hex(signing_key(date_stamp, sk), string_to_sign)
            headers["authorization"] = (
                f"AWS4-HMAC-SHA256 Credential={ak}/{scope}, "
                f"SignedHeaders={signed_headers}, Signature={signature}"
            )

            if keep_alive:
                conn = _get_keepalive_conn(host, request_timeout=request_timeout)
                _set_conn_timeout(conn, request_timeout)
            else:
                conn = http.client.HTTPSConnection(
                    host, timeout=_effective_request_timeout(request_timeout), context=_CTX)
            uri = path + ("?" + canonical_query if canonical_query else "")
            if _use_progress:
                body = _ProgressBody(payload, progress_label or key, conn=conn,
                                     request_timeout=request_timeout)   # 每次重试重建(exhausted 不可复用)
            else:
                body = payload if method in ("PUT", "POST") else None
            conn.request(method, uri, body=body, headers=headers)
            _work_budget_check("response-headers")
            _set_conn_timeout(conn, request_timeout)
            resp = conn.getresponse()
            # #364 S3: GET 侧对称补进度(备份中转是老账号源 → 新账号备份桶的整包下载, 此前
            # `resp.read()` 一次读完, 85MB 在 51KB/s 下静默 ~28 分钟)。仅 GET + 有 label 时走
            # 分块读; `_read_with_progress` 内部再按 Content-Length 判大小(小文件不打点)。
            if _WORK_DEADLINE is not None and method != "HEAD":
                data = _read_with_progress(resp, progress_label or key, conn=conn)
            elif method == "GET" and progress_label is not None:
                data = _read_with_progress(resp, progress_label)
            else:
                data = resp.read()
            resp_headers = dict(resp.getheaders()) if with_headers else None
            if not keep_alive:
                conn.close()
            # HTTP 5xx / 429 / 408 重试(R2 S3 API 偶发 InternalError,与网络异常重试对称)。
            # R2 侧偶发 500 InternalError 自愈,重试 1-2 次通常即成功,避免单文件 5xx
            # 致整批 ok!=total -> intraday 告警邮件轰炸(2026-07-30 修复)。
            # 429(TooManyRequests, R2 同 key 并发写限速~1 写/秒)/408(RequestTimeout) 是瞬时限流/超时,
            # 本层单请求重试; 与同文件 _classify_transfer_error 的 408/429→network 可重试口径对齐。
            # 425(TooEarly) 该函数也归 network(上层下一轮续传), 但本层**不重试**——R2 从未观测到
            # 该码, 不为未证实的码改生产重试语义(2026-11-30 审查低危①: 原注释误称 425 已对齐, 已订正)。
            # 依据: 10-21 589050-all.json [PUT] 429 无重试直接落 failed / 11-12 thsc_301079 回读 429。
            # attempt 0-3 重试(sleep 1s/2s/4s/8s),attempt 4(最后一次)return 让调用方记失败。
            if (resp.status in (408, 429) or resp.status >= 500) and attempt < attempts - 1:
                import time
                wait = 2 ** attempt  # 1s, 2s, 4s, 8s
                print(f"  ⚠ {method} {key} HTTP {resp.status} attempt {attempt+1}, {wait}s 后重试", file=sys.stderr)
                if keep_alive:
                    _drop_keepalive_conn(host)
                _work_budget_check("s3_request-backoff")   # #364 拦截点 b(第 2 道): 退避前
                _work_sleep(wait)
                continue
            if with_headers:
                return resp.status, data, resp_headers
            return resp.status, data
        except (ssl.SSLError, OSError, http.client.HTTPException) as e:
            last_exc = e
            if keep_alive:
                _drop_keepalive_conn(host)
            elif conn is not None:
                conn.close()
            if attempt < attempts - 1:
                import time
                wait = 2 ** attempt  # 1s, 2s, 4s, 8s
                print(f"  ⚠ {method} {key} attempt {attempt+1} 失败({type(e).__name__}: {e}), {wait}s 后重试", file=sys.stderr)
                _work_budget_check("s3_request-backoff")   # #364 拦截点 b(第 2 道): 退避前
                _work_sleep(wait)
            else:
                raise
    raise last_exc  # 不可达,防 mypy


def s3_head(key, bucket=None, keep_alive=False, with_len=False, timeout=None, attempts=5):
    """HEAD 对象取 ETag(不下载 body)。返回 (status, etag_str_or_None) 或 with_len 时 (status, etag, content_length_or_None)。

    R2 单 PUT 的 ETag=内容 md5(本项目 upload_r2.py 单 PUT 走此判定; multipart 上传的对象
    ETag=分片 md5 组合(形如 xxxx-N) 不是内容 md5, 对账须改用「存在 + Content-Length==本地大小」,
    见 cmd_verify_r2._check / _upload_one)。层2 上传对账 + 层3 verify-r2 均用它: HEAD 快(单请求 RTT ~0.3s),
    比对「R2 对象 == 本地整文件 md5」验证上传正确性/查漏传。
    网络异常/5xx 退避重试 5 次, 最终失败返回 (0, None) —— 调用方按「不一致/缺失」处理
    (补传方向安全, 宁多传不漏传)。
    keep_alive=True(2026-09-21 R2 根治): 复用线程本地连接连续 HEAD, 省跨境握手(~1s/次)。
    timeout(2026-12-03 G12 返修): 单次请求超时上限(秒), 取 min(timeout, 配置的 R2_UPLOAD_HTTP_TIMEOUT);
      默认 None = 沿用配置值(行为逐字不变)。核对场景传短超时, 不得继承云上 600s 的
      R2_UPLOAD_HTTP_TIMEOUT(否则 3 个文件核验就可能吞掉整个 systemd 预算)。
    attempts(2026-12-03 G12 返修): 总尝试次数, 默认 5 = 原语义(逐字不变)。核对场景传 1,
      失败即按「未核验」处理(补传方向安全), 不让 5 次重试+15s 退避叠爆总预算。
    """
    bkt = bucket or BUCKET
    host, ak, sk = _route_bucket(bkt)   # #178: 按目标桶选端点/凭据(备份桶→独立新账号)
    for attempt in range(attempts):
        conn = None
        # #364: HEAD 也是该轮内请求, 同样受内层预算约束(未启用时逐字不变)。
        _work_budget_check("s3_head-attempt")
        try:
            now = datetime.datetime.utcnow()
            amz_date = now.strftime("%Y%m%dT%H%M%SZ")
            date_stamp = now.strftime("%Y%m%d")
            payload_hash = hashlib.sha256(b"").hexdigest()
            path = f"/{bkt}"
            if key:
                path += "/" + quote(key, safe="/")
            headers = {
                "host": host,
                "x-amz-date": amz_date,
                "x-amz-content-sha256": payload_hash,
            }
            sorted_items = sorted(headers.items(), key=lambda x: x[0])
            canonical_headers = "".join(f"{k}:{v.strip()}\n" for k, v in sorted_items)
            signed_headers = ";".join(k for k, _ in sorted_items)
            canonical_request = "\n".join([
                "HEAD", path, "", canonical_headers, signed_headers, payload_hash,
            ])
            scope = f"{date_stamp}/{REGION}/{SERVICE}/aws4_request"
            string_to_sign = "\n".join([
                "AWS4-HMAC-SHA256", amz_date, scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            ])
            signature = _hmac_hex(signing_key(date_stamp, sk), string_to_sign)
            headers["authorization"] = (
                f"AWS4-HMAC-SHA256 Credential={ak}/{scope}, "
                f"SignedHeaders={signed_headers}, Signature={signature}"
            )
            if keep_alive:
                conn = _get_keepalive_conn(host)
                _set_conn_timeout(conn)
            else:
                _req_timeout = _effective_request_timeout()
                if timeout is not None:
                    _req_timeout = max(0.001, min(_req_timeout, float(timeout)))
                conn = http.client.HTTPSConnection(host, timeout=_req_timeout, context=_CTX)
            conn.request("HEAD", path, headers=headers)
            resp = conn.getresponse()
            etag = resp.getheader("ETag")
            status = resp.status
            content_len = resp.getheader("Content-Length")
            resp.read()
            if not keep_alive:
                conn.close()
            # 429/408 同 s3_request(P1, 2026-11-30): HEAD 回读 429 曾被误判为「对象不存在」;
            # 425 归 network 但本层不重试(同 s3_request 注释, 审查低危① 订正口径)。
            if (status in (408, 429) or status >= 500) and attempt < attempts - 1:
                wait = 2 ** attempt
                if keep_alive:
                    _drop_keepalive_conn(host)
                print(f"  ⚠ HEAD {key} HTTP {status} attempt {attempt+1}, {wait}s 后重试", file=sys.stderr)
                _work_budget_check("s3_head-backoff")
                _work_sleep(wait)
                continue
            if with_len:
                return status, etag, content_len
            return status, etag
        except (ssl.SSLError, OSError, http.client.HTTPException) as e:
            if keep_alive:
                _drop_keepalive_conn(host)
            if attempt < attempts - 1:
                wait = 2 ** attempt
                print(f"  ⚠ HEAD {key} attempt {attempt+1} 失败({type(e).__name__}: {e}), {wait}s 后重试", file=sys.stderr)
                _work_budget_check("s3_head-backoff")
                _work_sleep(wait)
            else:
                if with_len:
                    return 0, None, None
                return 0, None
    if with_len:
        return 0, None, None
    return 0, None


def cmd_list(prefix="", bucket=None):
    q = "list-type=2&max-keys=100"
    if prefix:
        q += f"&prefix={quote(prefix, safe='')}"
    status, data = s3_request("GET", "", query=q, bucket=bucket)
    bkt = bucket or BUCKET
    print(f"list {bkt} prefix={prefix or '(root)'} status={status}")
    print(data.decode("utf-8", errors="replace")[:3000])


def cmd_delete(key, bucket=None):
    """SigV4 DELETE 单 key。bucket=None 用默认 BUCKET(signal-data)。
    用于迁移后清理 signal-data/backup/ 旧 key。"""
    bkt = bucket or BUCKET
    status, data = s3_request("DELETE", key, bucket=bkt)
    if status == 204:
        print(f"✓ 删除 {bkt}/{key}")
    else:
        print(f"✗ 删除 {bkt}/{key} status={status} {data.decode('utf-8', errors='replace')[:300]}")
        # #231 H3 同模式(2026-10-17): 失败改 rc=1(此前静默 exit 0)。调用方全枚举:
        # 仅人工/文档用法(如 docs/ops/large-json-guard-sync-20260926.md);全仓无 shell
        # `if ! ... delete` 链、无定时调用方(r2_delete_prefix.py 用自身批量删除, 不走本命令)。
        sys.exit(1)


def cmd_clean_data_backup():
    """清理 signal-data/backup/ 全部旧 key（迁移到 signal-backup 后一次性清理）。
    列 signal-data(BUCKET)/backup/ 下所有 key 并 DELETE。"""
    keys = _list_keys("backup/", bucket=BUCKET)
    if not keys:
        print(f"{BUCKET}/backup/ 无 key,无需清理")
        return
    print(f"待清理 {BUCKET}/backup/ 共 {len(keys)} 个 key:")
    for k in keys:
        print(f"  - {k}")
    deleted = 0
    for key in keys:
        st, _ = s3_request("DELETE", key, bucket=BUCKET, keep_alive=True)
        if st == 204:
            deleted += 1
            print(f"  删除 {BUCKET}/{key}")
        else:
            print(f"  ⚠ 删除失败 {BUCKET}/{key} status={st}")
    print(f"{BUCKET}/backup/ 清理 {deleted}/{len(keys)}")


def cmd_upload(local, key):
    from r2_safe_write import protected as _protected_key
    if _protected_key(key):
        canonical = STATIC_DIR / ("data/" + key if key.startswith("nav_bucket/") else key)
        if Path(local).resolve() != canonical.resolve():
            sys.exit("protected raw upload requires canonical local path")
        lock = _acquire_lock_for_command("upload", [local, key])
        if lock is None:
            sys.exit("protected raw upload requires mutex")
        try:
            if _WORK_DEADLINE is None:
                _work_budget_begin("upload")
            path = Path(local)
            ok, total, _, _ = _upload_glob(path.parent, [path.name], key.rpartition("/")[0])
            if ok != total:
                sys.exit(1)
        finally:
            _release_r2_upload_lock(lock)
        return
    shared = key.startswith("data/") and key[5:] in build_export_manifest()
    lock = None
    if shared:
        if Path(local).resolve() != (STATIC_DIR / key).resolve():
            sys.exit("shared export upload requires canonical local path")
        lock = _acquire_lock_for_command("upload", [local, key])
        if lock is None:
            sys.exit("shared raw upload requires key mutex")
    try:
        payload = Path(local).read_bytes()
        status, data = s3_request("PUT", key, payload)
        if status == 200 and shared:
            hstatus, etag = s3_head(key, keep_alive=True)
            if hstatus != 200 or etag is None or etag.strip('"') != hashlib.md5(payload).hexdigest():
                sys.exit("shared raw upload HEAD did not confirm sent bytes")
        if status == 200:
            print(f"✓ {local} ({len(payload)}B) -> {PUBLIC}/{key}")
        else:
            print(f"✗ status={status}\n{data.decode('utf-8', errors='replace')[:1500]}")
            # #231 H3(2026-10-17): 失败改 rc=1, 与同类单文件命令对齐(cmd_upload_decommissioned
            # L2923 / cmd_upload_claude_backup L2956 均 sys.exit)。调用方
            # app/collector/intraday_snapshot.py:2180 判 `returncode == 0 and "✓" in stdout`,
            # 改后行为不变(失败早已走 else 分支);但消除"rc=0 却失败"的静默隐患(未来调用方踩坑)。
            sys.exit(1)
    finally:
        if lock is not None:
            _release_r2_upload_lock(lock)


def cmd_upload_lab():
    """上传 static-site/data/lab/*.json 到 R2 lab/ 前缀(2026-09-15 迁增量引擎, A 档整文件 md5)。

    lab JSON 由 scripts/lab/*.py 按 __file__ 写 ROOT(trade/)static-site/data/lab/,
    REPO=trade-data 时 trade-data/static-site/data/lab/ 可能不存在(或滞后), 回退 ROOT。
    盘后 17:50 全重算, 非交易日全省(增量最大确定性收益); 原串行自写循环由引擎
    8 线程 + 状态清单 + 层2 ETag 对账替代(告警噪音根治 2026-09-11 语义保留在引擎:
    单文件失败不异常中断, 末尾 ok<total 才 exit 1)。
    #212(2026-10-07): 失败 loud 化(on_fail → _notify_channel_upload_fail, 见 _channel_on_fail);
    此前该通道失败只被 deploy 链「全池抽 20 文件」概率性兜底, 用户侧静默。
    """
    lab = STATIC_DIR / "data/lab"
    if not lab.exists() or not any(lab.glob("*.json")):
        lab = ROOT / "static-site" / "data" / "lab"
    if not any(f.exists() for f in lab.glob("*.json")):
        sys.exit(f"无 lab json: {lab}")
    # 失败时引擎内部已 print FAILED_FILES + exit 1
    _incremental_upload(
        lab, ["*.json"], "lab", ".r2_lab_state.json", label="lab",
        gzip_compress=_channel_gzip_enabled("lab"),
        on_fail=_channel_on_fail(
            "lab", "upload-lab", "lab",
            "(lab/*.json 为首页「策略实验室」参数/回测/权重表数据源)"))
    # lab 原命令不 purge(前端 lab 数据经 /data/ rewrite 读 R2, 短 TTL), 保持不 purge。


def _infer_content_type(key):
    ext = os.path.splitext(key)[1].lower()
    return _CONTENT_TYPE_MAP.get(ext, "application/octet-stream")


# ---- R2 上行压缩(G15, 2026-12-03 起; 2026-12-04 推广到 lab/kelly-parts*) --------
# 凡 `_R2_CHANNELS` 标 `gzip: True` 的通道: 本地 gzip 后以「Content-Encoding: gzip」
# 上传, 上游字节降到 ~7-16%。浏览器/ fetch 透明解压, 前端零改动。
# 当前启用: trade-sim / trade-sim-json / lab / kelly-parts / kelly-parts-sdc。
# 选择依据(docs/ops 同批报告, 2026-12-03 隔离 key A/B 实测):
#   · 23.9MB html: gzip 1.70MB(7.1%), 上传 0.69-0.83s vs 原样 2.6-15.4s;
#     ssd.fx8.store 回读 br/gzip/identity 三形态解出的都是同一份明文(无双重编码)。
#   · 20.2MB json: gzip 2.45MB(12.1%), 上传 0.63s vs 3.04s; 三形态回读逐字节 == 源文件。
#   · .gz 独立对象(方案②)不带 CE 时浏览器直接打开是乱码, 需前端改造 ⇒ 不选;
#     Worker 侧压缩(方案③)不覆盖 ssd.fx8.store 的 R2 自定义域直链 ⇒ 不选。
# 回滚开关: R2_TRADESIM_GZIP=0(或 false/no/off) ⇒ 所有 gzip 通道回到原样明文上传。
#   状态清单里 encoding 字段与目标编码不符时, 下次上传自动整轮迁移(明文↔gzip 各一次),
#   不需要人工清状态文件。单通道回滚 = 把 `_R2_CHANNELS` 该行 gzip 改 False(同样触发一次
#   明文重传, 只影响该通道)。
#   ⚠ 操作口径(2026-12-03 审查 REV-1 运营项): 该开关必须**同时**作用于 upload 与 verify-r2
#   两个进程(同一条 deploy/r2_upload_async 链, 同一份 .env/环境变量)。两侧统一走
#   `_channel_gzip_enabled(label)`(唯一判据 = 通道表 gzip 标记 × 本开关):
#   只给 upload 开而 verify 没开(或反过来), verify 会把整池判为不一致 → 自动补传回它认为
#   的编码 = 悄悄把迁移/回滚撤销, 并触发「verify-r2 大量不一致」误报(#462 修④ 后标题)。
def _tradesim_gzip_enabled():
    v = (os.environ.get("R2_TRADESIM_GZIP", "1") or "").strip().lower()
    return v not in ("0", "false", "no", "off")


def _channel_gzip_enabled(label):
    """通道级上行 gzip 的唯一判据 = `_R2_CHANNELS` 该通道 `gzip: True` × 全局回滚开关。

    2026-12-04 R2 gzip 推广批1: 上传侧与 verify-r2 侧**必须同源**判定存储编码 —— 通道表是
    唯一事实源, 环境开关(`R2_TRADESIM_GZIP`)是所有 gzip 通道共用的总闸(设 0 全体回滚明文)。
    只把开关接到一侧(或把「是否 gzip」写死在调用点)会让另一侧按另一种编码对账整池判不一致
    并自动补传回它认为的编码 = 迁移/回滚被悄悄撤销(见上方 2026-12-03 G15 操作口径)。
    通道未登记或未标 gzip ⇒ False(明文), 与历史通道逐字兼容。"""
    for ch in _R2_CHANNELS:
        if ch["label"] == label:
            return bool(ch.get("gzip")) and _tradesim_gzip_enabled()
    return False


# 确定性 gzip 字节统一由下方 `_gzip_bytes(raw)`(流式分块, level=6 / mtime=0)承担。
# ⚠ 2026-12-04 批1: 此处原有同名 `_gzip_bytes(data)` 定义(2026-12-03 G15 新增)被下方旧定义
#   静默覆盖 = 第二份实现, 已删除(行为零变化: 下方定义一直生效)。两版字节仅 gzip 头 OS 字节
#   不同, 改动其中一版会让 ETag/备份减量判据漂移, 故收敛为单一实现。


def _header_lookup(hdrs, name):
    """大小写不敏感取响应 header(A3 返修, 2026-09-21 reviewer): dict(resp.getheaders()) 的 key
    保留 wire 原始大小写, 若 R2/网关回小写 etag 等, 直接 hdrs.get("ETag") 会 miss → multipart
    永远判失败 abort。用统一小写比对兜底。"""
    if not hdrs:
        return None
    low = name.lower()
    for k, v in hdrs.items():
        if k.lower() == low:
            return v
    return None


def _parse_upload_id(resp_body):
    """从 InitiateMultipartUploadResult XML 解析 UploadId; 失败返回 None。"""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(resp_body)
        for el in root.iter():
            if el.tag.split("}")[-1] == "UploadId" and el.text:
                return el.text.strip()
    except ET.ParseError as e:
        print(f"  ⚠ multipart create 响应解析失败({e})", file=sys.stderr)
    return None


# ---- multipart 断点续传 + 网络失败分类(2026-11-28 备份链 P0)----
# 痛点(11-24/27): public_fund.db 2.9G 跨境 multipart 中途 SSLEOFError, 旧实现「任一分片失败
# → DELETE?uploadId= 整个上传作废」→ 下一晚从 0 重传, 连续两晚失败。
# 修法: ①成功分片台账落盘(幂等) ②重跑先 ListParts 对账, 已传分片直接复用 ③只重传缺片
# ④失败分类(网络/数据/未知)写进错误正文, 供告警区分 ⑤分片级重试仍是 s3_request 既有
# 5 次(1/2/4/8s 退避), 不叠加外层重试(防 retry storm, memory batch-upload-arch-industry-refs)。
# ⑥2026-12-03 P0-A 例外: 只有 public_fund 大库在**同一进程内**最多 3 轮(有界、data 类不重试、
#   轮间退避 45s), 且每轮复用同一 gz/台账只补缺片 —— 不是全链 retry storm。
# 预算(最坏路径, 2026-12-03 P0-B 后): 单分片 5 次 × 分片超时 min(120, 全局) + 退避15s ≈ 615s
# (云上全局 600 ⇒ 分片 120; 旧值 5×600+15 ≈ 3015s ≈ 50 分钟, 12-02 part 1 卡死实证);
# 790MB gz 约 12 片 / 4 并发, 正常慢传不触发停滞判定。跨晚续传让「单晚失败」不再清零进度。
_MULTIPART_RESUME_MAX_AGE_DAYS = 7
_MULTIPART_RESUME_LOCK = threading.Lock()
_NETWORK_ERROR_MARKERS = (
    "ssl", "eof", "timed out", "timeout", "connection reset", "connection aborted",
    "broken pipe", "remote end closed", "tls", "network is unreachable", "temporarily unavailable",
)


def _classify_transfer_error(exc=None, status=None, detail=""):
    """把上传失败分成 network / data / unknown 三类(告警正文要能一眼分清该查网络还是查数据)。

    - network: SSL/EOF/超时/连接重置/5xx/408/429 —— 可重试, 跨晚续传有救
    - data:    4xx(签名/权限/长度/内容) —— 重试无意义, 要人查配置或数据
    - unknown: 兜底, 不掩盖
    """
    import errno, socket
    if status is not None:
        if status in (408, 425, 429) or status >= 500:
            return "network"
        if 400 <= status < 500:
            return "data"
    if exc is not None:
        if isinstance(exc, ssl.SSLError):
            return "network"
        if isinstance(exc, (ConnectionError, TimeoutError)):
            return "network"
        # DNS 解析失败(跨境链路抖动常见, EAI_NONAME/-2 等 errno 不在下方 errno 列表里)
        # 归 network=可重试; 归 data 会让告警正文把网络抖动写成本地数据问题。(S1, 2026-11-29)
        if isinstance(exc, socket.gaierror):
            return "network"
        if isinstance(exc, http.client.HTTPException):
            return "network"
        if isinstance(exc, OSError):
            if exc.errno in (errno.ECONNRESET, errno.ECONNABORTED, errno.ETIMEDOUT,
                             errno.EPIPE, errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH):
                return "network"
            return "data"
    low = (detail or "").lower()
    if any(m in low for m in _NETWORK_ERROR_MARKERS):
        return "network"
    return "unknown"


def _multipart_failure_status(kind):
    """multipart 失败 → 返回给调用方的状态码(把 data/network 类型透传出去)。

    2026-12-03 P2-1 修复: 分片级 data 失败(如 part 403)曾一律折叠成 500, 而外层
    (`_backup_public_fund_db` 轮次循环、`cmd_upload_db` 的 receipt.degraded)只按 HTTP
    status 分类 ⇒ 500 先被 `_classify_transfer_error` 判 network, 无意义地跑满 3 轮且
    日志/告警分类误标 network。data 类改用 4xx 透传, 外层直接得 data 并立即停。

    只用于 create / upload-part 阶段(这两阶段失败=对象未落地, 硬失败正确);
    **complete 阶段异常不得用它**(见 complete 异常分支注释: 回包丢失时对象可能已提交)。
    """
    if kind == "data":
        return 400
    if kind == "network":
        return 503
    return 500


def _multipart_resume_state_path():
    """断点续传台账路径(REPO/data, 与 .r2_db_backup_state.json 同域; 单测用 REPO 注入隔离)。"""
    return Path(os.environ.get("REPO", str(ROOT))) / "data" / ".r2_multipart_resume.json"


def _load_multipart_resume_state():
    try:
        data = json.loads(_multipart_resume_state_path().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_multipart_resume_state(state):
    """原子写台账(线程间加锁; 主线程调用, 防半写 JSON 致下次续传失效)。"""
    with _MULTIPART_RESUME_LOCK:
        p = _multipart_resume_state_path()
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(p.name + ".tmp")
            tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
            os.replace(tmp, p)
        except OSError as exc:
            print(f"  ⚠ multipart 续传台账写入失败({type(exc).__name__}: {exc}), 本轮不落进度",
                  file=sys.stderr)


def _remember_multipart_progress(resume_key, entry):
    state = _load_multipart_resume_state()
    state[resume_key] = entry
    _save_multipart_resume_state(state)


def _drop_multipart_progress(resume_key):
    state = _load_multipart_resume_state()
    if resume_key in state:
        state.pop(resume_key, None)
        _save_multipart_resume_state(state)


def _resume_entry_fresh(entry):
    try:
        created = float(entry.get("created_at", 0))
    except (TypeError, ValueError):
        return False
    return (time.time() - created) <= _MULTIPART_RESUME_MAX_AGE_DAYS * 86400


def _resume_identity_match(entry_identity, current_identity):
    """续传身份比对(2026-12-03 P0-C): 新口径 = gz sha256 内容身份, 兼容旧 size+mtime_ns 台账。

    - 完全相同 ⇒ 命中(自动身份 path/size/mtime_ns 与同内容新条目都走这条);
    - 新口径: chain + sha256 相同 ⇒ 命中(源库被重写、但确定性 gzip 后 gz 逐字节相同 ⇒
      旧夜已传分片可直接复用, 这正是 public_fund 每晚被 FOF 写 mtime 时仍能续传的正确判据);
    - 旧台账(无 sha256, 带 size/mtime_ns): 只有本夜源库 size+mtime_ns 与旧条目录入时逐位相同
      (⇒ 确定性 gzip 下本夜 gz 必与旧夜逐字节相同)才允许续传; 命中后调用方把台账升级为新口径。
    """
    if not isinstance(entry_identity, dict) or not isinstance(current_identity, dict):
        return entry_identity == current_identity
    if entry_identity == current_identity:
        return True
    cur_sha = current_identity.get("sha256")
    if cur_sha and entry_identity.get("sha256") == cur_sha \
            and entry_identity.get("chain") == current_identity.get("chain"):
        return True
    if not entry_identity.get("sha256") and entry_identity.get("size") is not None \
            and entry_identity.get("mtime_ns") is not None \
            and entry_identity.get("size") == current_identity.get("source_size") \
            and entry_identity.get("mtime_ns") == current_identity.get("source_mtime_ns"):
        return True
    return False


def _list_multipart_parts(key, upload_id, bucket):
    """ListParts: 返回服务端已收分片 {pn: etag}; 失败返回 (None, kind, detail)。

    续传前必须对账, 不能只信本地台账(对象可能已被 lifecycle 清理/abort)。
    """
    import xml.etree.ElementTree as ET
    try:
        st, data = s3_request("GET", key, query="uploadId=%s" % quote(upload_id, safe=""), bucket=bucket)
    except Exception as exc:  # noqa: BLE001 - 网络异常统一分类
        return None, _classify_transfer_error(exc=exc), f"{type(exc).__name__}: {exc}"
    if st != 200:
        detail = data[:200] if isinstance(data, (bytes, bytearray)) else str(data)[:200]
        return None, _classify_transfer_error(status=st, detail=str(detail)), f"ListParts status={st} {detail}"
    parts = {}
    try:
        root = ET.fromstring(data)
        for el in root.iter():
            if el.tag.split("}")[-1] != "Part":
                continue
            pn = etag = None
            for child in el:
                tag = child.tag.split("}")[-1]
                if tag == "PartNumber" and child.text:
                    pn = int(child.text)
                elif tag == "ETag" and child.text:
                    etag = child.text.strip()
            if pn is not None and etag:
                parts[pn] = etag
    except (ET.ParseError, ValueError):
        return None, "unknown", "ListParts 响应解析失败"
    return parts, None, None


def _multipart_upload(key, total, read_part, content_type, bucket=None, extra_headers=None,
                      before_complete=None, resume_identity=None, resume_chain=None):
    """大文件 multipart 上传: create/续传 -> 并行 upload-part -> complete(R2 官方流程)。

    2026-09-21 R2 上传失败根治: >100MB 单文件单 PUT 卡 600s 超时重试 5 次(放大器) →
    改 multipart 分片并行, 单片 64MiB 单请求时长 << HTTP/看门狗超时, 失败只重传片不整文件。
    注意: multipart 上传对象 ETag=分片组合(non-md5), 不参与 ETag=md5 对账(调用方以 complete
    200 视为内容就位; verify-r2 对 multipart 大文件改「存在 + Content-Length==本地大小」判定)。

    read_part(offset, size) -> bytes: 分片读取回调。内存 payload 与本地文件流两条来源共用本函数
    (后者见 _upload_multipart_file, 2026-10-25 public_fund.db 2.9G 备份新增, 防整文件进内存)。

    resume_identity(2026-11-28): 上传内容身份 dict。提供时启用跨进程断点续传: 成功分片 ETag
    落 REPO/data/.r2_multipart_resume.json; 下次同 key+同身份先 ListParts 对账, 只补缺片。
    失败时**不再 abort 整个上传**, 保留 upload_id 供下一轮续传(过期 dangling upload 依赖
    R2 桶级 lifecycle 清理; 该配置**本机无法核验**(GetBucketLifecycleConfiguration 403),
    属上线关主控确认项, 不能写成已确认事实)。
    resume_chain(2026-11-29 返修 BLOCK-1): 台账键改用**稳定链名**(如
    `backup_db/public_fund.db.gz`)而不是会按日轮换的目标 key。multipart upload_id 绑定在
    「创建时的 key」上(换 key 后 ListParts 必 404), 所以按日轮换的 key 必须走「稳定 staging
    key 上传 + 完成时服务端复制到当天目标 key」(见 _backup_public_fund_db); 身份也必须是
    稳定逻辑标识(源库 size/mtime_ns 或内容指纹), **不能取每晚新建的临时 gz 路径**。
    P0-C(2026-12-03): 内容指纹(gz sha256)优先; 旧 size+mtime_ns 台账经 _resume_identity_match
    兼容, 命中后升级为新口径。
    """
    sizes = _multipart_part_sizes(total)
    from concurrent.futures import ThreadPoolExecutor, as_completed
    starts = {}
    offset = 0
    for i, sz in enumerate(sizes, 1):
        starts[i] = offset
        offset += sz

    bkt = bucket or BUCKET
    # BLOCK-1(2026-11-29): resume_chain 提供时台账按稳定链名归档(不含日期), 否则回退旧语义
    # 「{bucket}/{key}」(供 claude-backup 等每天新 key、无跨晚收益的调用方保持行为不变)。
    resume_key = f"{bkt}/{resume_chain}" if resume_chain else f"{bkt}/{key}"
    upload_id = None
    uploaded = {}   # pn -> etag
    resume_entry = None

    if resume_identity is not None:
        entry = _load_multipart_resume_state().get(resume_key)
        if entry and entry.get("total") == total \
                and _resume_identity_match(entry.get("identity"), resume_identity) \
                and _resume_entry_fresh(entry):
            existing, kind, detail = _list_multipart_parts(key, entry.get("upload_id", ""), bucket)
            if existing is not None:
                upload_id = entry.get("upload_id")
                uploaded = {pn: etag for pn, etag in existing.items() if pn in starts and etag}
                print(f"  ↻ multipart 续传 {key}: 服务端已有 {len(uploaded)}/{len(starts)} 片, 只补缺片")
                if entry.get("identity") != resume_identity:
                    # P0-C: 旧口径(size+mtime)命中后立即升级台账为新内容口径 —— 即使本轮再断,
                    # 下次也按 gz sha256 命中, 不再因源库每晚被写而作废。
                    _remember_multipart_progress(resume_key, {
                        "upload_id": upload_id, "total": total, "identity": resume_identity,
                        "parts": dict(uploaded), "created_at": entry.get("created_at", time.time()),
                    })
                    print("  ↻ multipart 续传台账身份已升级为内容口径(gz sha256)")
            elif kind == "network":
                # MUST-1(2026-11-29): ListParts 是**瞬时网络失败**(SSL/EOF/超时/5xx/408/429)时,
                # 不能当「上传不存在」去 DELETE —— 那恰好会在网络抖动时销毁已传分片, 与续传初衷
                # 相反。保留 upload_id + 台账, 本轮直接失败(503), 下轮网络恢复再续传。
                print(f"  ⚠ multipart 续传 ListParts 瞬时网络失败({detail}), 保留 {entry.get('upload_id')} "
                      f"与台账, 本轮不传, 下轮续传", file=sys.stderr)
                return 503, (f"multipart network failure: ListParts {detail} "
                             f"(保留进度, 下轮续传)").encode("utf-8", errors="replace")
            else:
                # MUST-1 收口: 只有**服务端明确回 404/NoSuchUpload**(upload 真不存在)才重开;
                # data(403 等)/unknown(响应解析失败)都不是「确认不存在」, 同样保留进度, 防误删。
                confirmed_absent = ("status=404" in (detail or "")) or ("NoSuchUpload" in (detail or ""))
                if not confirmed_absent:
                    print(f"  ⚠ multipart 续传 ListParts 非确认不存在({kind}: {detail}), "
                          f"保留 {entry.get('upload_id')} 与台账, 本轮不传, 下轮再试", file=sys.stderr)
                    return 503, (f"multipart ListParts not-confirmed-absent: {detail} "
                                 f"(保留进度, 下轮再试)").encode("utf-8", errors="replace")
                print(f"  ⚠ multipart 续传台账存在但 ListParts 确认不可续({kind}: {detail}), 重开上传")
        if entry:
            # 旧 upload_id 不可用或身份已变: best-effort 清掉, 防 dangling(#315 同款)。
            if upload_id is None:
                old_uid = entry.get("upload_id")
                if old_uid:
                    try:
                        s3_request("DELETE", key, query="uploadId=%s" % quote(old_uid, safe=""), bucket=bucket)
                    except Exception:
                        pass
                _drop_multipart_progress(resume_key)

    if upload_id is None:
        # 1) create (POST /key?uploads=)
        try:
            st, data = s3_request("POST", key, payload=b"", query="uploads=", content_type=content_type,
                                  bucket=bucket, **({"extra_headers": extra_headers} if extra_headers else {}))
        except Exception as exc:  # noqa: BLE001
            kind = _classify_transfer_error(exc=exc)
            return _multipart_failure_status(kind), f"multipart {kind} create failed: {exc}".encode(
                "utf-8", errors="replace")
        if st != 200:
            kind = _classify_transfer_error(status=st, detail=str(data[:200]))
            return st, data
        upload_id = _parse_upload_id(data)
        if not upload_id:
            return 502, data
        if resume_identity is not None:
            resume_entry = {
                "upload_id": upload_id, "total": total, "identity": resume_identity,
                "parts": {}, "created_at": time.time(),
            }
            _remember_multipart_progress(resume_key, resume_entry)

    # 2) 分片并行 upload-part (PUT /key?partNumber=N&uploadId=)
    def _put_part(pn):
        try:
            part = read_part(starts[pn], sizes[pn - 1])
        except Exception as exc:  # noqa: BLE001 - 本地读失败=数据类
            return pn, None, f"part {pn} 本地读取失败({type(exc).__name__}: {exc})", "data"
        if len(part) != sizes[pn - 1]:
            return pn, None, f"part {pn} 读取不完整({len(part)}!={sizes[pn - 1]})", "data"
        q = "partNumber=%d&uploadId=%s" % (pn, quote(upload_id, safe=""))
        # keep_alive(2026-09-22 同类根治): 每线程连续传多个 part 复用线程本地连接, 省 part 间握手
        try:
            s, d, hdrs = s3_request("PUT", key, payload=part, query=q,
                                    content_type=content_type, with_headers=True, keep_alive=True,
                                    progress_label=f"{key} part{pn}/{len(sizes)}", bucket=bucket)
        except Exception as exc:  # noqa: BLE001 - s3_request 内部已重试 5 次, 这里只分类
            return pn, None, f"part {pn} {type(exc).__name__}: {exc}", _classify_transfer_error(exc=exc)
        if s == 200:
            etag = _header_lookup(hdrs, "ETag")
            if etag:
                return pn, etag, None, None
        err = d[:200] if isinstance(d, (bytes, bytearray)) else d
        return pn, None, f"part {pn} status={s} {err}", _classify_transfer_error(status=s, detail=str(err))

    missing = [pn for pn in sorted(starts) if pn not in uploaded]
    failure = None
    if missing:
        with ThreadPoolExecutor(max_workers=_MULTIPART_WORKERS) as pool:
            futs = {pool.submit(_put_part, pn): pn for pn in missing}
            for fut in as_completed(futs):
                pn, etag, err, kind = fut.result()
                if err:
                    failure = (pn, err, kind or "unknown")
                    continue
                uploaded[pn] = etag
                if resume_identity is not None:
                    resume_entry = {
                        "upload_id": upload_id, "total": total, "identity": resume_identity,
                        "parts": dict(uploaded), "created_at": time.time(),
                    }
                    _remember_multipart_progress(resume_key, resume_entry)
    if failure is not None or sorted(uploaded) != sorted(starts):
        # 新契约(2026-11-28): 不再 DELETE 作废整个上传 —— 保留 upload_id+已收分片,
        # 下一轮 ListParts 对账后只补缺片。过期 dangling upload 依赖 R2 桶级 lifecycle
        # (含 AbortIncompleteMultipartUpload)清理; 该配置未核验, 属上线关主控确认项。
        if resume_identity is not None:
            resume_entry = {
                "upload_id": upload_id, "total": total, "identity": resume_identity,
                "parts": dict(uploaded), "created_at": time.time(),
            }
            _remember_multipart_progress(resume_key, resume_entry)
            print(f"  ⚠ multipart 未完成 {key}: 已落进度 {len(uploaded)}/{len(starts)} 片, 下轮续传",
                  file=sys.stderr)
            if failure:
                _, err, kind = failure
                return _multipart_failure_status(kind), \
                    f"multipart {kind} failure: {err} (已保留 {len(uploaded)}/{len(starts)} 片, 下轮续传)".encode(
                        "utf-8", errors="replace")
            return 500, "multipart 缺分片, 进度已保留, 下轮续传".encode("utf-8", errors="replace")
        # 无续传身份(内存路径)保持旧语义: 作废上传, 返回失败。
        try:
            s3_request("DELETE", key, query="uploadId=%s" % quote(upload_id, safe=""), bucket=bucket)
        except Exception:
            pass
        if failure:
            _, err, kind = failure
            return _multipart_failure_status(kind), f"multipart {kind} failure: {err}".encode(
                "utf-8", errors="replace")
        return 500, "multipart 缺分片, abort".encode("utf-8", errors="replace")

    # 3) complete (POST /key?uploadId= + CompleteMultipartUpload XML)
    parts_xml = "".join(
        "<Part><PartNumber>%d</PartNumber><ETag>%s</ETag></Part>" % (pn, uploaded[pn])
        for pn in sorted(uploaded))
    body = ("<CompleteMultipartUpload>%s</CompleteMultipartUpload>" % parts_xml).encode("utf-8")
    complete_query = "uploadId=%s" % quote(upload_id, safe="")
    if before_complete is not None:
        before_complete(complete_query, body)
    try:
        st, data = s3_request("POST", key, payload=body,
                              query="uploadId=%s" % quote(upload_id, safe=""),
                              content_type="application/xml", bucket=bucket,
                              **({"extra_headers": extra_headers} if extra_headers else {}))
    except Exception as exc:  # noqa: BLE001 - complete 网络异常: 分片仍在, 保留进度下轮 complete
        if resume_identity is not None:
            _remember_multipart_progress(resume_key, {
                "upload_id": upload_id, "total": total, "identity": resume_identity,
                "parts": dict(uploaded), "created_at": time.time()})
        kind = _classify_transfer_error(exc=exc)
        # complete 异常**不用** _multipart_failure_status 的 4xx 映射: 这类异常(如回包丢失)
        # 对象可能已提交, 必须保持 5xx/503 让上层按「未确认」处理 —— r2_safe_write 正是靠
        # 「5xx/0=传输层未确认 → 按 write_id+sha 反查确认」还原「已提交但回包丢失」;
        # 4xx(尤其 400)在 r2_safe_write.py 被当成「条件写被拒=永久失败」, 映射过去会
        # 造成「已提交却报失败」。(2026-12-03 P2-1 实施时用真实套件抓到的边界)
        return 503 if kind == "network" else 500, \
            f"multipart {kind} complete failed: {exc} (分片已保留, 下轮续传)".encode(
                "utf-8", errors="replace")
    # HTTP 200 的 XML Error 也不是成功。
    if st == 200 and b"<Error" in data:
        st = 502
    if st == 200:
        if resume_identity is not None:
            _drop_multipart_progress(resume_key)
        return st, data
    # complete 非 200: best-effort abort(DELETE?uploadId=), 与旧语义一致(#315, 2026-11-01);
    # 同时清续传台账(上传已被服务端判死, 留着会误导下一轮)。
    if resume_identity is not None:
        _drop_multipart_progress(resume_key)
    if not extra_headers:
        try:
            s3_request("DELETE", key, query="uploadId=%s" % quote(upload_id, safe=""), bucket=bucket)
        except Exception:
            pass
    return st, data




def _record_confirmed_publication(key, payload, confirmed=True):
    """沿用 version=1 本地 export proof；远端确认才交 Ops 写发布回执。"""
    run_id = os.environ.get("R2_EXPORT_RUN_ID")
    proof_path = os.environ.get("R2_EXPORT_PROOF_PATH")
    if not run_id or not proof_path or not key.startswith("data/"):
        return
    proof = load_run_proof(proof_path, run_id, STATIC_DIR)
    if not proof_matches(STATIC_DIR / key, payload, proof, STATIC_DIR):
        return
    # 不能拿 multipart 长度或本地 proof 当远端 hash；同响应 GET 验完整 bytes。
    if confirmed:
        st, body = s3_request("GET", key, keep_alive=True, progress_label=key)
        if st != 200 or hashlib.sha256(body).digest() != hashlib.sha256(payload).digest():
            raise UnsafeWrite("publication remote SHA256 not confirmed")
    try:
        from delivery_evidence import record_publication
        result = record_publication(data_root=STATIC_DIR.parent.resolve(), run_id=run_id,
            object_name=key[5:], sha256=hashlib.sha256(payload).hexdigest(),
            size=len(payload), confirmed=confirmed)
        print("R2_PUBLICATION: " + json.dumps({"run_id": run_id, "key": key,
            "sha256": hashlib.sha256(payload).hexdigest(), "confirmed": confirmed,
            "receipt": result}, default=str))
    except Exception as exc:
        print(f"R2_PUBLICATION: receipt unavailable ({type(exc).__name__}); remote confirmed={confirmed}",
              file=sys.stderr)


def _recover_utcnow():
    """恢复路径当前时刻(UTC)。R2_RECOVER_NOW=ISO 注入冻结时钟(单测/回放用, L51 先例)。"""
    injected = os.environ.get("R2_RECOVER_NOW")
    if injected:
        return datetime.datetime.strptime(injected, "%Y-%m-%dT%H:%M:%SZ")
    return datetime.datetime.utcnow()


_TRADE_DAYS_CACHE = None      # (set[str], min YYYYMMDD, max YYYYMMDD); None=未加载未命中
_TRADE_DAYS_LOADED = False


def _trade_day_window():
    """交易日历窗口(集合/最早/最晚, YYYYMMDD)。源 = 本脚本代码树 data/trade_dates.txt
    (与 app.calendar._CACHE_PATH 同源, git 跟踪); 缺失/不可读 ⇒ None(调用方回退只排周末)。"""
    global _TRADE_DAYS_CACHE, _TRADE_DAYS_LOADED
    if _TRADE_DAYS_LOADED:
        return _TRADE_DAYS_CACHE
    _TRADE_DAYS_LOADED = True
    try:
        ds = {ln.strip() for ln in (ROOT / "data" / "trade_dates.txt").read_text().splitlines()
              if ln.strip()}
    except OSError:
        ds = set()
    _TRADE_DAYS_CACHE = (ds, min(ds), max(ds)) if ds else None
    return _TRADE_DAYS_CACHE


def _business_days_between(d1, d2):
    """d1→d2 之间的**交易日**数(剔周末+节假日; 只用于超期/重试龄判定, 输入是 date)。

    2026-11-15 审查 P1-4: 原实现只排周末, 长假周会提前耗尽「3 业务日」。现接交易日历
    data/trade_dates.txt(与 app.calendar 同源)。**缺历 / 日期区间超出日历覆盖时回退只排周末**
    (声明的已知偏差: 节假日周该回退会把龄算大 ⇒ 提前只报不试, 由超期事件兜底, 不影响正确性)。
    """
    if d2 <= d1:
        return 0
    win = _trade_day_window()
    if win:
        ds, lo, hi = win
        lo_s, hi_s = d1.strftime("%Y%m%d"), d2.strftime("%Y%m%d")
        if lo_s >= lo and hi_s <= hi:
            days, cur = 0, d1
            while cur < d2:
                cur += datetime.timedelta(days=1)
                if cur.strftime("%Y%m%d") in ds:
                    days += 1
            return days
    days, cur = 0, d1
    while cur < d2:
        cur += datetime.timedelta(days=1)
        if cur.weekday() < 5:
            days += 1
    return days


_RECOVER_AUTO_MAX_RETRY = 3      # 每对象自动重试上限(D2): 到顶只报不试, 人工 recover-protected 不受限
_RECOVER_AUTO_MAX_AGE_DAYS = 3   # 首次未决距今业务日上限(D2): 超龄只进超期事件不重试


def _recover_auto_skip(row):
    """自动模式跳过判定; 返回原因串(None=允许尝试)。未知输入不拦(fail-open 只影响重试, 不影响正确性)。"""
    if row.get("retry_count", 0) >= _RECOVER_AUTO_MAX_RETRY:
        return "retry-exhausted"
    fu = row.get("first_unresolved_at")
    if not fu:
        return None
    try:
        started = datetime.datetime.strptime(fu, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None
    if _business_days_between(started.date(), _recover_utcnow().date()) > _RECOVER_AUTO_MAX_AGE_DAYS:
        return "age-exhausted"
    return None


def cmd_recover_protected():
    """有界重入逐键日志；未知保持非零，不提供无条件重写/删日志逃生门。

    自动模式(R2_RECOVER_AUTO=1, 2026-11-14 B批 NAV 自动恢复接线): 由
    scripts/nav_journal_selfheal.py 在 fund_nav_upload_async.sh 收尾步调用, 复用本命令全部
    既有锁/预算/幂等语义, 只加三道门:
      ① preparing 跳过(下轮正常上传自愈, 不计 failure — 人工模式仍按原样计);
      ② unknown 且 retry_count>=3 或首次未决超 3 业务日 → 只计入 failures(如实非零), 不再尝试;
      ③ 尝试前 retry_count+1 先落盘 — 失败也计数, 不虚增不虚减(每次运行每键至多 +1)。
    人工模式(不设 env)行为逐字不变。

    2026-11-15 审查补强: ④ 单文件隔离容错 — 坏/半写 journal 只跳过该文件(打
    `skipped=unreadable` 标记行 + 计入非零 rc), 其余键照常处理, 不再整轮中止;
    自动模式同时给 SafeWriter 打开 gc 容错(存在不可解析 journal ⇒ 本轮零删除,
    保留全部文件与旧清单; 引用集不完整时删任何文件都可能删掉恢复锚点);
    ⑤ 「超 3 业务日」的龄计数走交易日历 data/trade_dates.txt(缺历回退只排周末, 见
    _business_days_between 的已知偏差声明); ⑥ 内层工作预算由调用方注入
    R2_UPLOAD_WORK_TIMEOUT(自愈步默认 600s, 见 nav_journal_selfheal.RECOVER_WORK_BUDGET)。
    """
    auto = os.environ.get("R2_RECOVER_AUTO") == "1"
    safe = SafeWriter(globals())
    # P1-2: 自动自愈轮容错 —— 单个损坏 journal 不得让整轮其余键都无法恢复。容错模式下
    # SafeWriter.gc 遇不可解析 journal 零删除并继续(引用集不完整不删任何文件; 默认严格
    # 失败契约不变, 人工模式照旧)。坏文件仍按 ④ 记 skipped + 非零 rc, 不静默。
    safe.gc_tolerate_unreadable = auto
    failures = []
    unreadable = []
    recovered_nav = []   # (key, sha256): 本轮从 journal 恢复确认的 nav_bucket 键(P3-3 账目同步)
    for path in sorted(safe.root.glob("*.json")):
        if path.name == "gc-manifest.json":
            continue
        _work_budget_check("protected-recovery")
        key = None
        lock = None
        try:
            try:
                row = json.loads(path.read_text())
                if not isinstance(row, dict) or not row.get("key"):
                    raise ValueError("journal 顶层非对象或缺 key")
            except (OSError, ValueError) as exc:
                # P1-2(2026-11-15 审查): 单文件隔离容错 —— 坏/半写 journal 只跳过本文件,
                # 其余键照常恢复; 打一行可 grep 标记并如实计入 rc(该键仍未恢复, 不静默)。
                unreadable.append(path.name)
                print("R2_RECOVERY: " + json.dumps({"journal": path.name, "skipped": "unreadable",
                      "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
                continue
            key = row["key"]
            lock = _acquire_r2_upload_lock(timeout=_remaining_work(),
                lock_path_override=_rlp.key_lock_path(f"{BUCKET}/overfit-pair" if key in _OVERFIT_PAIR else f"{BUCKET}/{key}"))
            if lock is None:
                raise UnsafeWrite("protected recovery requires key/pair mutex")
            row = safe.load(key)
            if auto and row.get("state") == "preparing":
                # preparing 由下一轮同通道正常上传重建 journal 自愈(设计 ③ 状态矩阵), 自动恢复不碰。
                print("R2_RECOVERY: " + json.dumps({"key": key, "state": "preparing",
                    "skipped": "self-heals-next-round"}))
                continue
            if auto and row.get("state") == "unknown":
                reason = _recover_auto_skip(row)
                if reason:
                    failures.append(key)
                    print("R2_RECOVERY: " + json.dumps({"key": key, "state": "unknown", "skipped": reason}))
                    continue
                row["retry_count"] = row.get("retry_count", 0) + 1
                safe.save(row)  # 先落盘再尝试: 崩溃也不丢计数
            safe.recover(row, retry_put=True)
            print("R2_RECOVERY: " + json.dumps({k: row.get(k) for k in
                ("key", "run_id", "write_id", "sha256", "state", "confirmed", "pending_purge", "pair_id")}))
            if row["state"] != "confirmed":
                failures.append(key)
            elif str(key).startswith("nav_bucket/"):
                recovered_nav.append((key, row.get("sha256")))
        except Exception as exc:
            failures.append(key or path.name)
            print(f"R2_RECOVERY: {key or path.name}: {exc}", file=sys.stderr)
        finally:
            if lock is not None:
                _release_r2_upload_lock(lock)
    if unreadable:
        print(f"R2_RECOVERY: 坏 journal {len(unreadable)} 个已跳过(其余键照常处理): {unreadable}",
              file=sys.stderr)
    # P3-3(2026-11-30): 恢复确认的 nav 桶回写状态账目。失败只告警不改变恢复 rc(账目问题
    # 不等于对象恢复失败); helper 内部只同步 sha256 与本地逐位一致的桶。
    if recovered_nav:
        try:
            _sync_nav_state_from_recovered(recovered_nav)
        except Exception as _e:  # noqa: BLE001
            print(f"[nav-state] ⚠ journal 恢复账目同步失败(不改恢复 rc): {_e}", file=sys.stderr)
    if failures or unreadable:
        sys.exit(1)


def _put_bytes(key, payload, bucket=None, extra_headers=None, before_complete=None):
    """固定 bytes 的公共传输入口；关键键必须先由 SafeWriter 签发逐键许可。"""
    if len(payload) >= _MULTIPART_THRESHOLD:
        return _multipart_upload(key, len(payload), lambda off, n: payload[off:off+n],
            _infer_content_type(key), bucket=bucket, extra_headers=extra_headers,
            before_complete=before_complete)
    return s3_request("PUT", key, payload, bucket=bucket, extra_headers=extra_headers,
                      keep_alive=True, progress_label=key)


def _upload_multipart(key, payload, content_type, bucket=None, extra_headers=None):
    """大文件 multipart 上传(内存 payload 入口, 既有调用方行为不变)。

    bucket(2026-10-10 #237): 目标桶; None = 默认主桶 BUCKET(既有调用方行为不变)。
      备份段(pre-upload 中转)上传目标为 BACKUP_BUCKET, 必须显式传入, 否则会写到主桶。
    extra_headers(2026-12-03 G15): 透传到 create-multipart(如 Content-Encoding: gzip)。
    """
    return _multipart_upload(key, len(payload), lambda off, n: payload[off:off + n], content_type,
                             bucket=bucket, extra_headers=extra_headers)


def _read_file_part(path, offset, size):
    """读本地文件 [offset, offset+size) 一片; 短读返回实际字节, 由调用方判定不完整。"""
    with open(path, "rb") as f:
        f.seek(offset)
        return f.read(size)


_AUTO_RESUME_IDENTITY = object()   # 未显式给身份时的哨兵: 回退「文件 path/size/mtime_ns」旧语义


def _upload_multipart_file(key, path, content_type, bucket=None, extra_headers=None,
                           resume_identity=_AUTO_RESUME_IDENTITY, resume_chain=None):
    """大文件 multipart 上传(本地文件流式入口, 不把整文件读进内存)。

    为什么需要独立入口(2026-10-25 public_fund.db 2.9G R2 备份):
      云上 RAM 仅 3G, `_upload_multipart` 要求 payload 全量常驻内存, 且原实现还把每片 slice
      再复制一份(payload 内存翻倍) ⇒ 2.9G 文件必 OOM。本入口每片现读现传(4 并发 × 64MiB
      ≈ 峰值 256MiB)。
    2026-11-28: 传入源文件身份启用跨晚断点续传 —— 失败不再作废整个上传, 下一晚 ListParts
    对账后只补缺片(治 11-24/27 public_fund 2.9G 跨境 SSLEOF 连败)。
    2026-11-29 返修 BLOCK-1: 默认身份仍是上传文件自身 path/size/mtime_ns(适合「文件本身跨晚
    稳定」的调用方); 对 public_fund 这类**每晚重建临时 gz**的调用方, 必须由调用方显式传入
    **稳定逻辑身份**(源库 size/mtime_ns)+ resume_chain(稳定链名), 否则身份每晚都变 ⇒ 续传
    永不命中。传 resume_identity=None 表示显式关闭续传(不落台账)。
    """
    st = os.stat(path)
    if resume_identity is _AUTO_RESUME_IDENTITY:
        resume_identity = {"path": os.path.abspath(path), "size": st.st_size,
                           "mtime_ns": st.st_mtime_ns}
    return _multipart_upload(
        key, st.st_size, lambda off, n: _read_file_part(path, off, n), content_type, bucket=bucket,
        resume_identity=resume_identity, resume_chain=resume_chain,
        **({"extra_headers": extra_headers} if extra_headers else {}))


def _upload_file_to_key(key, path, content_type, bucket=None, extra_headers=None,
                        resume_identity=_AUTO_RESUME_IDENTITY, resume_chain=None):
    """把一个本地文件上传到 R2 指定 key: >=100MB 走流式 multipart, 否则整文件单 PUT。

    resume_identity/resume_chain 只作用于 multipart 分支(见 _upload_multipart_file)。
    """
    if os.path.getsize(path) >= _MULTIPART_THRESHOLD:
        return _upload_multipart_file(key, path, content_type, bucket=bucket,
                                      resume_identity=resume_identity, resume_chain=resume_chain,
                                      **({"extra_headers": extra_headers} if extra_headers else {}))
    with open(path, "rb") as f:
        return s3_request("PUT", key, f.read(), content_type=content_type, bucket=bucket,
                          **({"extra_headers": extra_headers} if extra_headers else {}))


def _upload_glob(local_dir, glob_patterns, r2_prefix, include_gz=True, exclude_fn=None,
                 only_files=None, on_success=None, verify_etag=False, payload_validator=None,
                 on_payload_confirmed=None, verify_before_put=False, gzip_compress=False,
                 skip_if_same=False, unverified_out=None):
    """通用 glob 上传：local_dir 下按 patterns 匹配文件，上传到 R2 r2_prefix/。

    R2 key = r2_prefix/{相对 local_dir 的路径}。返回 (ok, total, failed_rels, uploaded_keys)。
    only_files(可选, 2026-08-23): 显式文件列表(Path 列表, 须位于 local_dir 下), 非 None 时
    跳过 glob 直接上传该列表 —— cmd_upload_etf_hist 增量上传用(调用方先按状态清单筛出
    有变化的文件)。glob_patterns 此时仅占位不参与匹配; exclude_fn 同样不生效(调用方已筛)。
    on_success(可选, 2026-08-25): 回调 (Path f, str rel) -> None, 每个文件 PUT 成功后
    在主线程 as_completed 循环内同步调用(非 worker 线程)—— cmd_upload_fund_nav 用它做
    分片 checkpoint 断点续传(kill 后从断点续传而非全量重跑, 治「超时 kill→状态缺失→
    下次更慢全量→再被 kill」恶性循环)。回调抛异常会中断整批(调用方自行保证幂等)。
    failed_rels = 失败文件的 rel 列表(相对 local_dir 的路径,如 sw_801030-all.json),
    供调用方(cmd_upload_index)打印 FAILED_FILES 行供 intraday_snapshot.sh 抓取引用到告警 body。
    unverified_out(可选, #462 2026-12-29): set, 非 None 时收集「PUT 200 但 HEAD 未取到
    ETag(无法确认落地内容)」的 rel —— 详见下方 _upload_one 内注释; 引擎(_incremental_upload)
    用它做下轮优先对账, 不入账 on_success/checkpoint(防 12-28 158078 假成功固化链复发)。
    uploaded_keys = 成功上传的 R2 key 列表(如 ["industry/industry-all.json"]),
    供调用方调 purge_cache 清 CF edge 缓存。
    include_gz 参数已废弃(.gz 不再生成,CF 自动 br 压缩替代)。
    exclude_fn: 可选回调 (Path) -> bool,返回 True 则跳过该文件(如 upload-all-data 排除
    已在独立命令处理的文件,避免双副本上传)。
    skip_if_same(2026-12-28, 调研 docs/ops/alert-triage-20261228.md 条2 根治): 每文件 PUT 前
    先 HEAD 比 ETag, 与 R2 现有对象逐位一致(ETag==本地整文件 md5)则跳过 PUT(key 不进
    uploaded_keys, 调用方据此少 purge 一次)——供「本地多写入方 + 推送频次低」错配的 key
    (schedule_stats.json)幂等补推, 避免盲推。不一致/HEAD 不到照传(保守不跳); 大于
    multipart 阈值照传(沿用 verify_before_put 的既有边界)。单文件失败(重试3次仍错)不中断整批,继续上传后续文件。

    并发上传(ThreadPoolExecutor 8 线程)：186 文件串行 3-5min -> 并发约 30-60s。
    R2 S3 API 支持并发(AWS SDK 默认 10-20 并发),8 线程保守安全;
    每线程独立 HTTPSConnection(无共享状态),ssl.SSLContext 线程安全。
    2026-07-24: intraday 频率从 30min 缩 15min,采集需 <7min,R2 串行成瓶颈,改并发。
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed
    # #462: threading 局部导入(与上行同款) —— 本函数被多个 AST 沙箱测试
    # (test_codex_r2_alert_delivery / test_overfit_* 等)抽源码进受限 ns 执行,
    # ns 不含模块级 threading, 函数内局部导入保证沙箱可跑(2026-12-29 全量教训)。
    import threading

    local_dir = Path(local_dir)
    if only_files is not None:
        # 显式列表模式:跳过 glob 与 exclude_fn,直接用调用方筛好的文件集。
        files = sorted(set(Path(f) for f in only_files))
    else:
        files = []
        for pat in glob_patterns:
            files.extend(local_dir.glob(pat))
        # 去重 + 排序
        files = sorted(set(files))
        # exclude_fn 过滤(如 upload-all-data 排除已在独立命令处理的文件,避免双副本)
        if exclude_fn:
            before = len(files)
            files = [f for f in files if not exclude_fn(f)]
            excluded = before - len(files)
            if excluded:
                print(f"  排除 {excluded} 个文件(已在独立命令处理)")
    # 方案3 通用防护:过滤 broken symlink / 不存在文件(glob 把 broken symlink 也算匹配,
    # exists() 对 broken symlink 返回 False)。trade-data/static-site/ 的 trade_sim_*.html
    # symlink 指向 trade/static-site/,目标被删时 symlink 变 broken,read_bytes 会抛
    # FileNotFoundError;此处提前过滤避免 _upload_one 撞 broken symlink。
    broken = [f for f in files if not f.exists()]
    if broken:
        print(f"⚠ 跳过 {len(broken)} 个不存在/broken-symlink 文件(首个: {broken[0]})")
        files = [f for f in files if f.exists()]
    if not files:
        print(f"⚠ {local_dir} 下 {glob_patterns} 无匹配文件")
        return 0, 0, [], []
    # #441(2026-12-25 dry-run 假演练修复): --dry-run 下 _upload_glob 全通道零写短路。
    # 病史: 白名单把它列为 dry-run 消费方, 但它此前无 _DRY_RUN 分支 ⇒ upload-offshore-fund /
    # upload-fund-score(#438 双前缀)在 --dry-run 下仍真 PUT。此处打印将上传清单后直接返回成功
    # (ok=total, failed=[], uploaded_keys=[]——keys 留空使下游 purge_cache 天然空转, 零网络写),
    # 不再进 SafeWriter/pair 锁/线程池。多文件 PUT/大文件 multipart 分支全部不触达。
    # globals().get 而非裸 _DRY_RUN: 既有源码形状测试(test_r2_purge_delivery / test_codex_r2_alert_delivery)
    # 会 ast 抽出单个函数在**受限命名空间** exec, 其中没有 _DRY_RUN; 用 globals().get(默认 False) 兼容
    # 这两种运行环境(真实模块 globals 有 _DRY_RUN; 受限命名空间缺省即非 dry-run), 不误伤既有测试。
    if globals().get("_DRY_RUN", False):
        print(f"[dry-run] {local_dir} -> {PUBLIC}/{r2_prefix}/ 将 PUT {len(files)} 个文件(零网络写):")
        for f in files:
            print(f"  - {r2_prefix}/{f.relative_to(local_dir)}")
        return len(files), len(files), [], []
    from r2_safe_write import SafeWriter, UnsafeWrite, protected as _protected_key, PAIR as _OVERFIT_PAIR
    safe = SafeWriter(globals()) if any(_protected_key(f"{r2_prefix}/{p.relative_to(local_dir)}") for p in files) else None
    pair_payloads, pair_rows, pair_error = {}, {}, None
    pair_lock = None
    if any(f"{r2_prefix}/{p.relative_to(local_dir)}" in _OVERFIT_PAIR for p in files):
        try:
            pair_lock = _acquire_r2_upload_lock(
                timeout=_remaining_work(),
                lock_path_override=_rlp.key_lock_path(f"{BUCKET}/overfit-pair"))
            if pair_lock is None:
                raise UnsafeWrite("overfit pair mutex unavailable")
            for key in _OVERFIT_PAIR:
                p = STATIC_DIR / key
                if p.parent.resolve() != local_dir.resolve():
                    raise UnsafeWrite("overfit pair requires canonical local paths")
                pair_payloads[key] = p.read_bytes()
                if p not in files:
                    files.append(p)
            pair_rows = safe.prepare_pair(pair_payloads)
        except Exception as exc:
            pair_error = str(exc)
        except BaseException:
            if pair_lock is not None:
                _release_r2_upload_lock(pair_lock)
            raise
    total = len(files)

    _unv_tls = threading.local()

    def _upload_one(idx_f):
        res = _upload_one_impl(idx_f)
        # #462: 把 impl 置的线程本地 unverified 标志带出为第 7 元素(impl 与本包装同跑在
        # 同一个 pool worker 线程, threading.local 天然一一对应, 不受并发 worker 干扰)。
        return (*res, getattr(_unv_tls, "unverified", False))

    def _upload_one_impl(idx_f):
        i, f = idx_f
        _unv_tls.unverified = False   # #462: 每文件先清(impl 与包装同跑在一个 worker 线程)
        # #364 拦截点 c: 每个文件开始前查剩余预算 —— 剩余不够再开一个新文件是纯浪费。
        _work_budget_check("upload-file")
        rel = f.relative_to(local_dir)
        key = f"{r2_prefix}/{rel}"
        key_lock = None
        shared_key = key.startswith("data/") and key[5:] in build_export_manifest()
        try:
            if shared_key or (_protected_key(key) and key not in _OVERFIT_PAIR):
                key_budget = _remaining_work()
                key_lock = _acquire_r2_upload_lock(
                    timeout=None if key_budget is None else max(0, key_budget),
                    lock_path_override=_rlp.key_lock_path(f"{BUCKET}/{key}"))
                if key_lock is None:
                    return (i, False, rel, 0, "shared key mutex unavailable", None)
            # 方案2:read_bytes 移进 try 块。broken symlink 的 read_bytes() 抛
            # FileNotFoundError,原代码在 try 外面不捕获致 _upload_glob 整批崩溃
            # (违背 docstring "单文件失败不中断整批"承诺)。移进 try 后单文件失败
            # 仅记日志跳过,不影响其他文件上传。
            payload = pair_payloads[key] if key in pair_payloads else f.read_bytes()
            if payload_validator is not None and not payload_validator(f, payload):
                return (i, False, rel, 0, "export proof changed before PUT", None)
            if os.environ.get("R2_EXPORT_PROOF_PATH"):
                _record_confirmed_publication(key, payload, confirmed=False)
            size = len(payload)
            md5_local = hashlib.md5(payload).hexdigest()
            # G15(2026-12-03): trade-sim 两通道本地 gzip 后上传, 带 Content-Encoding: gzip。
            # 受保护对象(PAIR/SafeWriter)不走压缩 —— 它们的 payload 校验/备份语义按明文定义。
            sent_payload = payload
            put_headers = None
            if gzip_compress and not _protected_key(key):
                sent_payload = _gzip_bytes(payload)
                put_headers = {"content-encoding": "gzip"}
            sent_size = len(sent_payload)
            md5_sent = hashlib.md5(sent_payload).hexdigest() if gzip_compress else md5_local
            if _protected_key(key):
                if key in _OVERFIT_PAIR and pair_error:
                    raise UnsafeWrite(pair_error)
                row = pair_rows[key] if key in pair_rows else safe.prepare(key, payload)
                safe.commit(row, payload)
                if os.environ.get("R2_EXPORT_PROOF_PATH"):
                    _record_confirmed_publication(key, payload)
                if on_payload_confirmed is not None:
                    on_payload_confirmed(f, str(rel), size, md5_local, hashlib.sha256(payload).hexdigest())
                return (i, True, rel, size, None, key)
            if ((verify_before_put and shared_key) or skip_if_same) and sent_size <= _MULTIPART_THRESHOLD:
                hs, he = s3_head(key, keep_alive=True)
                if hs == 200 and he is not None and he.strip('"') == md5_sent:
                    if os.environ.get("R2_EXPORT_PROOF_PATH"):
                        _record_confirmed_publication(key, payload)
                    if on_payload_confirmed is not None:
                        on_payload_confirmed(f, str(rel), size, md5_local, hashlib.sha256(payload).hexdigest())
                    return (i, True, rel, size, None, None)  # verified same bytes; no PUT or purge

            if sent_size > _MULTIPART_THRESHOLD:
                # 大文件 multipart(2026-09-21 R2 根治): 单 PUT 卡 600s 超时重试 5 次放大器,
                # 改 create/并行 part/complete, 单片 64MiB 单请求时长可控。multipart 对象
                # ETag=分片组合(non-md5), complete 200 即内容就位, 不做 ETag=md5 对账。
                status, data = _upload_multipart(key, sent_payload, _infer_content_type(key),
                                                 extra_headers=put_headers)
                if status == 200:
                    if shared_key:
                        hs, he, hl = s3_head(key, keep_alive=True, with_len=True)
                        if hs != 200 or hl is None or int(hl) != sent_size:
                            return (i, False, rel, size, "shared multipart HEAD length mismatch", None)
                    if os.environ.get("R2_EXPORT_PROOF_PATH"):
                        _record_confirmed_publication(key, payload)
                    if on_payload_confirmed is not None:
                        on_payload_confirmed(f, str(rel), size, md5_local, hashlib.sha256(payload).hexdigest())
                    return (i, True, rel, sent_size, None, key)
                return (i, False, rel, sent_size,
                        f"multipart status={status} {data[:200] if isinstance(data, (bytes, bytearray)) else data}", None)
            status, data = s3_request("PUT", key, sent_payload, keep_alive=True,
                                      progress_label=f"{r2_prefix}/{rel}",
                                      extra_headers=put_headers)
            if status == 200:
                # 层3 上传正确性对账(verify_etag=True 时): PUT 后 HEAD 取 ETag 与本地整文件
                # md5 比对, 不一致记上传失败(传上去的内容不对)。HEAD 失败(etag=None, 网络抖动/
                # 404)不判失败 —— 刚 PUT 成功, 对账通道传可信 ETag 更可能是 HEAD 抖动,
                # 若判失败会误报告警(09-10 事故链教训); 只有 ETag 明确存在且 != 本地 md5 才判失败。
                # keep_alive(2026-09-22 主上传通道补接, 2026-09-21 R2 根治只接了 verify-r2 通道):
                # PUT + 对账 HEAD 复用线程本地连接, 省每文件 2 次跨境握手(TCP 1.16s/首字节 2.10s),
                # 21957 文件(如 fund-nav)6225s -> ~1500-2000s, 治 deploy 攥锁 2h47m 连锁超时。
                if verify_etag or shared_key:
                    _st, etag = s3_head(key, keep_alive=True)
                    if shared_key and (_st != 200 or etag is None):
                        return (i, False, rel, size, "shared HEAD unavailable", None)
                    if etag is not None and etag.strip('"') != md5_sent:
                        return (i, False, rel, sent_size,
                                f"ETag对账不一致 etag={etag} 存储md5={md5_sent}", None)
                    if etag is None:
                        # #462(2026-12-29, docs/ops/r2-channel-rca-20261229.md §3.1):
                        # PUT 200 但 HEAD 未取到 ETag ⇒ 不判失败也不假成功。旧代码直接放行
                        # 记成功 → on_success 入账 → _save_state 固化本地指纹 → 下轮「待传 0」
                        # 永久跳过(12-28 158078 假成功固化链)。改为: 仍算当轮成功(HEAD 抖动
                        # 不误报, 09-10 教训保留), 但置 unverified 标志 —— 调用方(引擎)对
                        # unverified 键不推进 state, 下轮必重传对账; 连续两轮未确认才升级告警。
                        _unv_tls.unverified = True
                if os.environ.get("R2_EXPORT_PROOF_PATH"):
                    _record_confirmed_publication(key, payload)
                if on_payload_confirmed is not None:
                    on_payload_confirmed(f, str(rel), size, md5_local, hashlib.sha256(payload).hexdigest())
                return (i, True, rel, sent_size, None, key)
            return (i, False, rel, sent_size, f"status={status} {data[:200]}", None)
        except (OSError, FileNotFoundError) as e:
            # 文件读失败(broken symlink/权限/IO 错):size 未知填 0,跳过该文件继续整批
            return (i, False, rel, 0, f"读文件失败({type(e).__name__}: {e})", None)
        except Exception as e:
            return (i, False, rel, 0, f"异常({type(e).__name__}: {e})", None)

        finally:
            if key_lock is not None:
                _release_r2_upload_lock(key_lock)

    ok = 0
    failed_rels = []
    uploaded_keys = []
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(_upload_one, (i, f)) for i, f in enumerate(files, 1)]
            done = 0
            for fut in as_completed(futures):
                i, success, rel, size, err, key, unverified = fut.result()
                done += 1
                if success:
                    ok += 1
                    if key is not None:
                        uploaded_keys.append(key)
                    if unverified:
                        # #462: PUT 200 但 HEAD 未确认 ⇒ 不触发 on_success(on_success=已确认
                        # 成功语义; 触发会把 checkpoint/done_map 固化成「已确认」, kill 后
                        # 断点续传直接跳过未确认键 = 12-28 假成功链换形态复发)。改记名单。
                        if unverified_out is not None:
                            unverified_out.add(str(rel))
                        print(f"[{done}/{total}] ⚠ {rel} PUT 后 HEAD 未取得 ETag, 记 unverified(下轮优先对账)")
                    else:
                        if on_success is not None:
                            on_success(local_dir / str(rel), str(rel))
                        print(f"[{done}/{total}] ✓ {rel} ({size}B)")
                else:
                    print(f"[{done}/{total}] ✗ {rel} {err}")
                    failed_rels.append(str(rel))
    finally:
        if pair_lock is not None:
            _release_r2_upload_lock(pair_lock)
    print(f"共上传 {ok}/{total} -> {PUBLIC}/{r2_prefix}/")
    return ok, total, failed_rels, uploaded_keys


def _file_md5(path):
    """A 档指纹: 整文件字节 md5(大部分通道; 无天天变元数据字段的文件本体指纹)。"""
    return hashlib.md5(path.read_bytes()).hexdigest()


def _norm_state_val(v):
    """归一化状态 files 的值: 双字段 {size, md5} -> (size, md5); 旧单字段 md5 字符串 -> (None, md5)。"""
    if isinstance(v, dict):
        return (v.get("size"), v.get("md5"))
    if isinstance(v, str):
        return (None, v)  # etf-hist/fund-nav 旧状态: {name: md5字符串}, 迁移后兼容读取
    return (None, None)


def _kelly_parts_md5(path):
    """B 档指纹(kelly-parts / kelly-parts-sdc): 剔除 generated_at/period_cutoffs/buy_amount
    后规范化序列化 md5。

    三字段=生成器元数据(生成时刻+滚动周期切点+本金常量), 前端零消费(已 grep app.js/lab.js
    核实: _simParseTrades / _labKellyParseTrades 只取 fields/fIdx/quadrants, 顶层三字段不读);
    不剔除则天天变致增量失效(复现 etf-hist exported_at 先例)。json 解析失败退化为整文件字节
    md5(坏文件必与上次不同 -> 触发重传, 失败方向宁多勿漏)。

    #219 治本(2026-10-06): 生成端已**撤出**这三字段(parts 文件只含 {fields,quadrants}, 且
    sort_keys 规范化, 见 signal_kelly_backtest.py _dump), 故此处 pop 对现产物是 no-op。保留本
    函数=①平滑过渡(旧 R2/旧状态里仍含三字段的产物照旧按 B 档判定, 不产生状态失配)②防御未来
    生成端回流元数据。撤出后 file_md5 ≡ 本 B 档指纹 ⇒ 上传链(跳过判据)与 verify-r2(整文件
    ETag)两把尺子合流: 本体不变则「跳过 + 0 补传」, 本体真变/R2 破坏或丢失则两处都照旧发现。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        if isinstance(payload, dict):
            payload.pop("generated_at", None)
            payload.pop("period_cutoffs", None)
            payload.pop("buy_amount", None)
            raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            return hashlib.md5(raw.encode("utf-8")).hexdigest()
    except (OSError, ValueError):
        pass
    return hashlib.md5(path.read_bytes()).hexdigest()


def _etf_hist_md5(path):
    """C 档指纹(etf-hist): 剔除 exported_at 后规范化序列化 md5(先例原版 _fingerprint 同口径)。

    exported_at 天天变但与数据本体无关(前端零消费), 不剔除则天天判全变致增量失效。"""
    raw = None
    try:
        with open(path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        if isinstance(payload, dict):
            payload.pop("exported_at", None)
            raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (OSError, ValueError):
        raw = None
    if raw is None:
        return hashlib.md5(path.read_bytes()).hexdigest()
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


# ---- export-guard L5 (2026-10-03): 上传前将被覆盖 key COPY 到备份桶 (§25 备份先于覆盖机制化) ----
# pre-upload/ 保留天数 = _PREUPLOAD_RETENTION_DAYS, 已移至顶部 #393 参数集中区(单一事实源)。

# ---- #393(2026-12-17): 备份桶 prune 删除防护 + 失败告警(派单约束3/5) ----
# 背景: 此前 _prune_layer 删除失败只 print ⚠ / _prune_pre_upload 吞异常且不查 DELETE 状态码
# (非 204 也被计入 deleted)——删除失败完全静默, 旧备份堆积无人知晓。
# 告警四元组: tier=critical(severe=True) / dedup window=21600s(6h) / 聚合域=按(bucket, layer)
# / 首报策略=首报必达(同 _notify_channel_upload_fail 家族口径)。
# 登记表: docs/ops/alert-checker-registry-20261015.md(#393 行)。


def _notify_prune_alert(bucket, layer, reason, detail, sample=None):
    """备份桶 prune 失败/中止告警(#393 约束3: 删除失败=告警不静默, 走既有 notify 链)。

    stable dedup key = r2_prune_{bucket}_{layer}(对象标识入键, L60), 6h 窗防轰炸;
    同窗内新失败被抑制属预期(下轮 prune 自动重试, 幂等)。⚠ 自测涉及本路径必须先打桩
    notify(§18 L48 / memory notify-script-selftest-must-stub)。"""
    try:
        sys.path.insert(0, str(ROOT / "scripts"))
        import notify  # noqa: E402
        _dk = f"r2_prune_{bucket}_{layer}"
        if not notify.check_dedup(_dk, 21600):
            sample_txt = ""
            if sample:
                sample_txt = "\n样本(最多5条): " + ", ".join(str(s) for s in sample[:5])
            notify.send(
                f"[告警] R2 备份桶 prune 异常: {bucket}/{layer} ({reason})",
                f"upload_r2.py 备份桶保留规则执行异常({reason})。\n"
                f"桶: {bucket}\n层: {layer}\n详情: {detail}{sample_txt}\n"
                f"含义: 过期旧备份未被清理, 备份桶会持续增长逼近免费额度(10GiB)。\n"
                f"处置: 检查 LIST/DELETE 网络与凭证后重跑对应上传命令(prune 随上传同轮执行), "
                f"或人工复核保留参数(顶部 #393 参数区)。本轮已中止删除的, 需人工确认后重跑。",
                severe=True, from_prefix="[告警]",
            )
            notify.update_dedup(_dk)
    except Exception as _e:
        print(f"⚠ notify 告警发送失败(不阻塞): {_e}", file=sys.stderr)


def _prune_safety_check(bucket, layer, stale, keep_keys, limit=None):
    """#393 约束5 删除前防护: 待删集与不可删底线集对账 + 单轮删除量上限(按层)。

    - 底线对账(F2 返修: keep 必须**独立构造**, 不许再写 `set(keys)-set(stale)`——那是
      stale 的补集, 与 stale 数学上恒不相交 = 死防护): stale ∩ keep_keys 非空 ⇒ 窗口参数
      配错(0/负数)/时钟漂移/判定逻辑回归, 告警并中止(宁可不删也不错删)。
      keep_keys 由调用点独立构造: pre-upload/=当日完整前缀(纯前缀匹配, 与 stale 判定的
      日期解析+cutoff 两条路径, 窗口配 0/负或 cutoff 算错即拦截); _prune_layer/=每 name
      最新守卫 key(回归断言: 守卫逻辑被未来改动破坏时拦截)+当日日期 key;
      _prune_state_captures/=当日 state key(独立字符串构造)。
    - 单轮上限(F1 返修按层校准): len(stale) > limit ⇒ 告警并中止本轮删除, 留人工复核。
      limit 缺省 = R2_PRUNE_MAX_DELETE_PER_LAYER[layer], 无按层配置时用缺省
      R2_PRUNE_MAX_DELETE_PER_ROUND(各层量级依据见参数区注释)。
    返回 (ok, reason): ok=True 放行; ok=False 已发告警, 调用方必须跳过本轮删除。"""
    if not stale:
        return True, ""
    inter = sorted(set(stale) & set(keep_keys))
    if inter:
        _notify_prune_alert(bucket, layer, "whitelist-intersection",
                            f"待删集与不可删底线集相交 {len(inter)} 个(窗口参数配错/时钟漂移/判定回归)",
                            sample=inter)
        return False, f"whitelist-intersection n={len(inter)}"
    cap = limit if limit is not None else R2_PRUNE_MAX_DELETE_PER_LAYER.get(
        layer, R2_PRUNE_MAX_DELETE_PER_ROUND)
    if len(stale) > cap:
        _notify_prune_alert(bucket, layer, "over-max-per-round",
                            f"单轮待删 {len(stale)} 个 > 上限 {cap}")
        return False, f"over-max-per-round {len(stale)}>{cap}"
    return True, ""


def _prune_pre_upload(today_str, label="", now=None):
    """删除 BACKUP_BUCKET/pre-upload/ 下超过保留期(默认 1 天, _PREUPLOAD_RETENTION_DAYS)的旧备份 key。

    按 key 前缀日期 `pre-upload/<YYYYMMDD>/` 解析, 早于 cutoff 直接 DELETE。
    #393(2026-12-17, F1/F2 返修): ①删除前底线对账(当日前缀, 独立构造)+单轮上限(按层,
      pre-upload/=6000, 实测日峰值 4244×1.4; _prune_safety_check, 约束5);
    ②DELETE 必须返回 204 才计成功, 失败收尾统一告警(约束3, 原「吞异常不查状态码」根治);
    ③LIST 失败也告警(否则旧 key 堆积无人知晓)。prune 本身仍不抛、不影响上传主流程。
    now(测试注入用): 缺省 datetime.now()。
    """
    bkt = BACKUP_BUCKET
    try:
        keys = _list_keys("pre-upload/", bucket=bkt)
    except Exception as e:
        _notify_prune_alert(bkt, "pre-upload/", "list-failed",
                            f"{type(e).__name__}: {e}")
        return
    if not keys:
        return
    now_dt = now or datetime.datetime.now()
    cutoff = now_dt.date() - datetime.timedelta(days=_PREUPLOAD_RETENTION_DAYS)
    stale = []
    for k in keys:
        m = re.match(r"pre-upload/(\d{8})/", k)
        if not m:
            continue
        try:
            d = datetime.datetime.strptime(m.group(1), "%Y%m%d").date()
        except ValueError:
            continue
        if d < cutoff:
            stale.append(k)
    if not stale:
        return
    # #393 约束5(F2 返修: 独立构造底线, 不用 stale 补集): 当日完整前缀 key 永不可删——
    # 纯前缀匹配(与本函数 stale 判定的「日期解析+cutoff」是两条独立路径), 窗口参数配 0/负
    # 或 cutoff 计算错时当日 key 落进 stale, 在此拦截 + 单轮上限(按层, pre-upload/=6000)。
    today_prefix = f"pre-upload/{now_dt.strftime('%Y%m%d')}/"
    keep_keys = {k for k in keys if k.startswith(today_prefix)}
    ok, reason = _prune_safety_check(bkt, "pre-upload/", stale, keep_keys)
    if not ok:
        print(f"[{label}] ⚠ pre-upload prune: 安全检查不过({reason}), 本轮中止删除", flush=True)
        return
    # 2026-10-05 #174 同类面排查: 原串行逐 key DELETE 且无进度输出, 若 stale 达几千
    # (7 天×多通道 force_full 备份积累会被 .r2 停滞判据无输出误杀), 改 8 线程并行
    # + 每 128 个打进度行(日志滚动=停滞判据放行)。DELETE 幂等, 失败留待下轮 prune(#393 起失败告警)。
    failed = []
    def _del_one(k):
        try:
            st, _ = s3_request("DELETE", k, bucket=bkt, keep_alive=True)
            if st != 204:  # #393: 非 204 不计成功(原版不查状态码, 假计数)
                failed.append(k)
        except Exception:
            failed.append(k)

    from concurrent.futures import ThreadPoolExecutor, as_completed
    deleted = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(_del_one, k) for k in stale]
        for fut in as_completed(futs):
            fut.result()
            deleted += 1
            if deleted % 128 == 0 or deleted == len(stale):
                print(f"[{label}] ⚠ pre-upload prune: 删除 {deleted}/{len(stale)} 过期备份 key", flush=True)
    ok_n = len(stale) - len(failed)
    print(f"[{label}] ⚠ pre-upload prune: 删除 {ok_n}/{len(stale)} 个过期备份 key(>{_PREUPLOAD_RETENTION_DAYS}天)", flush=True)
    if failed:  # #393 约束3: 删除失败告警不静默(幂等留待下轮, 但必须有人知晓)
        _notify_prune_alert(bkt, "pre-upload/", "delete-failed",
                            f"{len(failed)}/{len(stale)} 个过期 key 删除失败", sample=failed)


def _backup_overwritten_keys(r2_keys, label, md5_map=None, equivalent_md5_map=None):
    """把将被 PUT 覆盖的既有 R2 key 先**客户端中转**备份到 BACKUP_BUCKET/pre-upload/<YYYYMMDD>/<key>。

    #237(2026-10-10)根因修复: 备份语义由「服务端 COPY(x-amz-copy-source)」改为
    「老账号端点 GET 源对象 → 校验 → 新账号端点 PUT 到备份桶 → 回读校验」。
    原因: R2 的 CopyObject 源桶只在**签名凭据所属账号**内解析,源桶 signal-data(老账号)/
    目标桶 signal-backup2(新账号)跨账号 ⇒ 自 10-05 切桶起 100% 404 NoSuchBucket,护栏实际
    能力 = 0(详见 docs/ops/preupload-copy-rootcause-20261008.md、
    docs/ops/237-r2-overwrite-backup-guard-design-20261009.md §4.2)。客户端中转绕开服务端
    COPY 语义,与 #178「第二套端点+凭据按桶路由」架构相容。

    落地校验(P1~P6,证「备份真落地」而非「PUT 返回 200」):
      P1 源 HEAD(with_len) → (st, etag_s, size_s);R2 无此 key ⇒ 视为无覆盖必要(跳过, 现状语义)
      P2 减量: 当日备份与源的完整 MD5 ETag/长度均一致, 或 #176 覆盖无损失 ⇒ 跳过
      P3 GET 源体(老账号): 状态 200 且 len(body) == size_s,否则 failed(记「GET 短读/失败」)
      P4 源 md5: 单 PUT 源比 md5(body) == etag_s;multipart 源(etag 含 `-`)只比长度
      P5 PUT 目标(新账号): <100MB 单 PUT;>=100MB 走 _upload_multipart(bucket=BACKUP_BUCKET)
      P6 目标回读(s3_head with_len): 单 PUT 比 etag_t == md5(body);multipart 比 Content-Length
      ⇒ 全过 copied += 1;任一环 failed += 1 + 记结构化样本(key/环节/实际值)
    失败方向 fail-closed(宁多备不漏备): 单 PUT 的 200-but-not-landed 平台异常由 P6 兜住。

    2026-10-05 并行化+减量(#176)保留: 8 线程并发(ThreadPoolExecutor + keep_alive 线程本地连接),
    减量增加完整 MD5 ETag/长度均一致的当日备份复用。§25 语义(某 key PUT 之前其备份必须已完成)不变: 本函数**整体先于**
    _upload_glob 的 PUT 批量执行, 并行只发生在本函数内部, 备份与 PUT 之间仍是「整批备份完 → 整批 PUT」。
    r2_keys: {r2_key: local_md5} 或 list(r2_key)(list 不参与 #176 判据, 仍可复用同内容备份)。
    equivalent_md5_map(2026-12-03 G15, 可选): {r2_key: 明文内容 md5}。用于「只换存储编码、
    内容不变」的场景(明文 ↔ gzip 迁移): R2 旧对象 ETag == 明文 md5 表示内容与本地源完全相同,
    只是编码不同 —— 覆盖后可从本地源无损再生, 备份不增加可恢复性, 跳过(P2 同款减量)。
    真正的内容变更(源 md5 也变了)不会命中本判据, 照常备份(§25 不削弱)。

    返回 (copied, skipped, failed, samples):
      samples = 失败样本列表 [{key, stage, detail}](最多 50 条, 供调用点结构化日志/后续告警)。
      调用点第一阶段(#237 §4.4)**不阻断**上传, 只记结构化日志。
    """
    today = datetime.date.today().strftime("%Y%m%d")
    print(f"[{label}] 备份开始 day={today} run_id={os.getpid()}-{time.time_ns()}", flush=True)
    if not r2_keys:
        _prune_pre_upload(today, label)
        return 0, 0, 0, []
    if isinstance(r2_keys, (list, tuple)):
        items = [(k, None) for k in r2_keys]
    else:
        items = [(k, v) for k, v in r2_keys.items()]
    total = len(items)
    copied = 0
    skipped = 0
    failed = 0
    samples = []
    _samples_lock = threading.Lock()

    def _fail(key, stage, detail):
        nonlocal failed
        failed += 1
        with _samples_lock:
            if len(samples) < 50:
                samples.append({"key": key, "stage": stage, "detail": detail})

    def _backup_one(key, local_md5):
        nonlocal copied, skipped
        # #364 拦截点 c: 备份阶段每个文件开始前查剩余预算(备份段实测可占 679–1359s, 是预算大户)。
        _work_budget_check("backup-file")
        backup_key = f"pre-upload/{today}/{key}"
        # ---- P1: 源 HEAD(带长度)。源桶 = 主桶 BUCKET(老账号端点, _route_bucket 自动路由) ----
        try:
            st, etag_s, size_s = s3_head(key, bucket=BUCKET, keep_alive=True, with_len=True)
        except Exception as _e:
            _fail(key, "HEAD源", f"异常 {_e}")
            return
        if st != 200:
            return   # R2 无此 key(首次上传), 无覆盖风险, 不备份(与现状语义一致)
        # ---- 备份桶是否已有今天备份(减量输入) ----
        try:
            bk_st, _bk_etag, bk_size = s3_head(backup_key, bucket=BACKUP_BUCKET,
                                               keep_alive=True, with_len=True)
        except Exception as _e:
            _fail(key, "HEAD备份桶", f"异常 {_e}")
            return
        # Reuse current-day backup bytes only: strict full MD5s and valid integer lengths.
        # Standard quoted HTTP ETags are accepted; multipart/weak/malformed tags fall back.
        def _reuse_size(value):
            if type(value) is int:
                return value if value >= 0 else None
            if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
                try:
                    return int(value)
                except ValueError:
                    pass
            return None

        def _reuse_md5(value):
            pattern = r'(?:[0-9a-f]{32}|"[0-9a-f]{32}")'
            if isinstance(value, str) and re.fullmatch(pattern, value):
                return value.strip('"')
            return None

        source_size, backup_size = _reuse_size(size_s), _reuse_size(bk_size)
        source_md5, backup_md5 = _reuse_md5(etag_s), _reuse_md5(_bk_etag)
        if (bk_st == 200 and source_size is not None and source_size == backup_size
                and source_md5 is not None and source_md5 == backup_md5):
            skipped += 1
            return
        # ---- P2: 减量(#176): 备份桶已有今天备份 且 R2 内容 == 本地将传指纹 → 覆盖无损失, 跳过 ----
        _equiv_md5 = (equivalent_md5_map or {}).get(key)
        if bk_st == 200 and local_md5 is not None and etag_s is not None and (
                etag_s.strip('"') == local_md5
                or (_equiv_md5 is not None and etag_s.strip('"') == _equiv_md5)):
            skipped += 1
            return
        # G15: 「只换存储编码、内容不变」——R2 旧对象 == 明文源 md5 ⇒ 内容可从本地源无损再生,
        # 备份不增加可恢复性, 跳过。与上面不同, 不要求「今天已有备份」: 这正是编码迁移首轮
        # 的场景(否则 196MB 明文会被整批下载+转存到备份桶, 白白吃掉迁移轮的窗口)。
        # 真内容变更(源 md5 也变)不会命中 ⇒ 照常走 P3-P6 备份(§25 不削弱)。
        if _equiv_md5 is not None and etag_s is not None and etag_s.strip('"') == _equiv_md5:
            skipped += 1
            return
        # ---- P3: GET 源体(老账号) ----
        # #364 S3: 带 progress_label —— 备份中转是「老账号 GET 整包 + 新账号 PUT 整包」两段,
        # PUT 段已打「↑ 上传中」, GET 段此前零输出(85MB 慢链路可静默数十分钟)。同一标签下用
        # 「↓ 下载中」区分方向; 小文件(<8MiB)不打点。
        try:
            gst, body = s3_request("GET", key, bucket=BUCKET, keep_alive=True,
                                   progress_label=f"备份 {key}")
        except Exception as _e:
            _fail(key, "GET", f"异常 {_e}")
            return
        if gst != 200 or not isinstance(body, (bytes, bytearray)):
            _fail(key, "GET", f"status={gst}")
            return
        body = bytes(body)
        if size_s is not None and len(body) != int(size_s):
            _fail(key, "GET", f"短读 len={len(body)} != size={size_s}")
            return
        # ---- P4: 源 md5 自校验(multipart 源 ETag 非 md5, 只比长度) ----
        src_md5 = hashlib.md5(body).hexdigest()
        src_multipart = "-" in (etag_s or "")
        if not src_multipart and etag_s is not None and src_md5 != etag_s.strip('"'):
            _fail(key, "源校验", f"md5={src_md5} != etag={etag_s}")
            return
        # ---- P5: PUT 目标(新账号; >=100MB 走 multipart, 目标桶必须显式传 BACKUP_BUCKET) ----
        ctype = _infer_content_type(key)
        if len(body) >= _MULTIPART_THRESHOLD:
            pst, pdata = _upload_multipart(backup_key, body, ctype, bucket=BACKUP_BUCKET)
            tgt_multipart = True
        else:
            # #364 ④: 备份 PUT 补 progress_label —— 85MB 级大文件单 PUT 慢时也打「[备份 xxx] ↑ 上传中
            # x/y MiB」, 消灭 10-29 那 43 分钟黑屏(此前只有主上传 PUT 带标签, 备份段全程零输出)。
            # 阈值沿用 s3_request 内的 _PROGRESS_PUT_MIN(8MiB): 小于它不打点, 小文件不刷屏。
            pst, pdata = s3_request("PUT", backup_key, payload=body, bucket=BACKUP_BUCKET,
                                    content_type=ctype, keep_alive=True,
                                    progress_label=f"备份 {key}")
            tgt_multipart = False
        if pst != 200:
            _fail(key, "PUT", f"status={pst} "
                  f"{(pdata[:200] if isinstance(pdata, (bytes, bytearray)) else pdata)}")
            return
        # ---- P6: 目标回读校验(证「备份真落地」; 静默失败的兜底网) ----
        try:
            t_st, t_etag, t_len = s3_head(backup_key, bucket=BACKUP_BUCKET, keep_alive=True, with_len=True)
        except Exception as _e:
            _fail(key, "回读", f"异常 {_e}")
            return
        if t_st != 200:
            # 审查低危②(2026-11-30): 重试耗尽后不能一律写「不存在」——429/408/425/5xx 是限流/服务异常,
            # 只有 404 才是目标缺失; 仍记失败(不静默), 但告警正文要能一眼分清查网络还是查数据。
            if t_st == 404:
                _fail(key, "回读", "目标对象不存在 status=404")
            elif t_st in (408, 425, 429) or t_st >= 500:
                _fail(key, "回读", f"回读限流/服务异常 status={t_st}(重试耗尽, 非目标缺失)")
            else:
                _fail(key, "回读", f"回读失败 status={t_st}")
            return
        if tgt_multipart or src_multipart:
            ok = (t_len is not None and int(t_len) == len(body))
            if not ok:
                _fail(key, "回读", f"Content-Length={t_len} != len={len(body)}")
                return
        else:
            if t_etag is None or t_etag.strip('"') != src_md5:
                _fail(key, "回读", f"etag={t_etag} != md5={src_md5}")
                return
        copied += 1

    from concurrent.futures import ThreadPoolExecutor, as_completed
    done = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(_backup_one, k, m) for k, m in items]
        for fut in as_completed(futures):
            fut.result()  # 异常已被 _backup_one 内部消化(失败记样本不抛)
            done += 1
            # 进度行(看门狗 #174 停滞判据放行: 备份阶段有输出=有工作, 不被停滞判据误杀);
            # 它是「完成计数」不是字节流动, 故刻意不用 `[N/M]` 方括号格式、不带 (NB) ——
            # `(NB)` 只留给真实字节流动的进度行(PUT ↑ / GET ↓), 这样 r2_upload_async.sh 按
            # `(NB)` 求和得到的就纯是流量增量, 不被计数行污染(低速判据按 >10 文件批次才启用)。
            if done % 64 == 0 or done == total:
                print(f"[{label}] 备份 {done}/{total} 已备份 {copied} 跳过 {skipped}", flush=True)
    if copied:
        print(f"[{label}] ✓ 备份 {copied} 个将被覆盖 key -> {BACKUP_BUCKET}/pre-upload/{today}/ (export-guard L5)", flush=True)
    if skipped:
        print(f"[{label}] ➖ 减量跳过 {skipped} 个 key(同内容备份可复用或覆盖无损失)", flush=True)
    if failed:
        for s in samples[:5]:
            print(f"[{label}] ⚠ 备份失败样本 {s['key']} [{s['stage']}] {s['detail']}", flush=True, file=sys.stderr)
    _prune_pre_upload(today, label)
    return copied, skipped, failed, samples


# ---- #253-c1(2026-10-17): 周日白天大批量 full 延后夜间/凌晨轮 ----
# 证据(docs/ops/watchdog-tradesim-slowkill-20261011.md §5-c1,用户已拍板「周日上线时点可后移」):
#   同一跨境通道(异步链)周日凌晨 2 轮 **100% 成功**(366s / 709s),周日傍晚 2 轮 **0/2 被看门狗
#   低速 kill**;trade-sim 单轮 full = 204.8MB(103 文件单 PUT 串完)⇒ 傍晚链路 ~0.27MiB/s 传不完,
#   被 kill 后 marker 残留 → 下轮又全量,烧人工。
# 做法(粒度按任务书,不扩大改动面):仅「周日 + 当前时刻落在**白天禁窗 8:00-23:00** 内 + 这三通道 +
#   已有状态文件(非首次/无状态全量)」把 full 延后到夜间(≥23:00)或次日凌晨轮;白天轮改按**平日
#   增量逻辑**走(指纹扫描,秒级),并落一行明确日志(时刻 + 通道 + 原因 + 「延迟到夜间/凌晨轮」)。
# 禁窗口径 = 8 <= hour < 23(2026-10-17 独立复查裁决点①后收窄):00:00-07:59 **放行** full —— 凌晨
#   正是上表两个历史成功窗口(02:16 / 05:11),而原「hour<23」把它们一并禁掉,加上现存调度里没有
#   23:00-23:59 的例行轮 ⇒ 三通道 full 在多数周根本没有可执行轮次(名实不符);收窄后凌晨轮 full 一次
#   即完成本周任务,与「错峰到成功窗口」的设计意图一致,marker 残留的 full 补偿契机也随凌晨轮回归。
# 粒度说明(2026-10-17 复查 §六 #1 记录, 无 bug):延后判定由**每个通道**各自取 _now() ⇒ 同一轮若
#   跨 23:00(前通道已过点、后通道未过),会出现「部分通道 full、部分延后」,属自洽(各通道独立轮)。
# 口径差异(2026-10-17 复查低危项记录):本开关用 _now()=Asia/Shanghai 显式时区;verify-r2 的周日
#   全量对账用本地 date.today()。云上宿主=CST 同区 ⇒ 无差异;仅「zoneinfo 缺失 + 宿主非北京时区」
#   两个条件同时成立才可能分裂(当前不存在),届时表现为两侧对「是否周日」判定差一天,已记录不改码。
# 平日 / 夜间(≥23:00)/ 非这三通道 / 首次无状态全量(走 export-guard L3 原路)一律不受本开关影响。
# 另两类 full「本轮必须跑完、不延后」:编码迁移轮(REV-1a)与进度因编码不符被整份丢弃的轮
#   (REV-3,如「gzip 迁移轮被 kill + 切回明文 + 内容未变」)——延后成增量会以旧编码账目收口。
# 依赖已核(L3694-3695):verify-r2 的「周日全量对账」独立按 weekday 判定,与上传通道 mode 无关 ⇒
#   延后期间「R2 侧对象丢失/状态漂移」仍被周日 verify-r2 全量检出并自动补传(**漂移防护不丢**)。
_NIGHT_FULL_DEFER_CHANNELS = frozenset({"trade-sim", "trade-sim-json", "index"})
_NIGHT_FULL_DEFER_FROM_HOUR = 8      # 白天禁窗起点(含):00:00-07:59 放行 full(历史成功窗口)
_NIGHT_FULL_DEFER_HOUR = 23          # 白天禁窗终点(不含):23:00 起恢复 full(不含 23:00 前一刻)
_NOW_OVERRIDE_ENV = "R2_NOW_OVERRIDE"  # 测试冻结运行时刻用(§18 L51,禁写死日期字面量)


def _now():
    """当前北京时间(Asia/Shanghai;取不到 zoneinfo 时降级本地时区=本机即北京)。

    可注入冻结: env ``R2_NOW_OVERRIDE=<ISO8601>``(如 ``2026-10-18T14:00:00``)⇒ 返回该时刻。
    §18 L51 时敏铁律:「周日 / 23:00」这类时刻判定的用例必须注入/冻结运行时刻、禁写死日期字面量;
    此处把「取时刻」收敛为单点,用例设 env 即冻结,无需替换标准库 date/datetime 类(那样会假失败)。
    ⚠ 本变量**仅供自测冻结**,生产环境(云上 systemd / deploy.sh)一律不要设置:注入合法值会直接
    改变「是否周日 / 是否白天禁窗」的判定口径(2026-10-17 复查低危项 #6 结论:非法值已回退,故
    仅需此文档化提醒,不改码)。
    口径与 ``_is_intraday_hours``(:193)同款:Asia/Shanghai 优先 + 本地降级。
    """
    override = os.environ.get(_NOW_OVERRIDE_ENV, "").strip()
    if override:
        try:
            return datetime.datetime.fromisoformat(override)
        except ValueError:
            print(f"⚠ {_NOW_OVERRIDE_ENV} 非法({override!r}), 回退系统时间", file=sys.stderr)
    try:
        from zoneinfo import ZoneInfo
        return datetime.datetime.now(ZoneInfo("Asia/Shanghai"))
    except Exception:  # noqa: BLE001 - 与 _is_intraday_hours 同款兜底
        return datetime.datetime.now()


def _phase_timing(label, phase, started_at, extra=""):
    """B-0(2026-10-23): data-large 上传三段耗时埋点(**纯日志, 零行为变更**)。

    只对 data-large 输出(其余 11 个增量通道日志保持原样, 不增噪音)。格式固定可 grep:
      [timing] phase=fingerprint elapsed=12.3s channel=data-large files=23 pending=21
      [timing] phase=preupload_backup elapsed=947.8s channel=data-large copied=21 skipped=2 failed=0
      [timing] phase=upload elapsed=473.0s channel=data-large ok=21 total=21
      [timing] phase=total elapsed=1420.8s channel=data-large
    目的: 把「备份约占持锁时长 2/3」从模型推断变成实测(方案 docs/ops/r2-lock-plan-20261023.md §3.1/§3.2)。
    """
    if label != "data-large":
        return
    print(f"[timing] phase={phase} elapsed={time.time() - started_at:.1f}s "
          f"channel={label}{(' ' + extra) if extra else ''}", flush=True)


def _read_checkpoint(ckpt_path):
    """读分片续传进度文件, 返回 (files_map, readable, encoding)。**不打印**(调用方按场景发声)。

    readable 语义:
      - True  + 非空 dict ⇒ 有可用进度;
      - True  + 空 dict   ⇒ 没有进度文件(首次/上轮已清理), 不算损坏;
      - False             ⇒ 文件在但 parse 不出合法结构(写坏/半截/被改成别的东西)。
    调用方约定(#360): marker 残留时 readable=False **必须退全量**(fail-closed),
    不许把「读失败」当「空进度」静默续传 —— 空集与全量在本引擎等价安全, 但一旦将来
    有人在这里加「按空集跳过」的分支就会变成漏传, 所以损坏必须能被识别出来。

    encoding(2026-12-03 G15 返修 REV-1b): 进度条目的「R2 实际存储编码」。无该字段(旧版进度)
    ⇒ None, 由调用方按通道兼容: 明文通道视同 identity; gzip 通道或编码迁移轮无从判定,
    一律忽略旧进度重传(宁重传, 不可把另一种编码的已传文件当本轮已传)。
    """
    try:
        with open(ckpt_path, "r", encoding="utf-8") as f:
            st = json.load(f)
        if not isinstance(st, dict) or not isinstance(st.get("files"), dict):
            return {}, False, None
        enc = st.get("encoding")
        return st["files"], True, (enc if isinstance(enc, str) else None)
    except FileNotFoundError:
        return {}, True, None
    except (OSError, ValueError):
        return {}, False, None


def _prioritize_changed(changed, local_dir, priority_rels):
    """把上次失败的桶排到待传清单最前(2026-11-30 批次2;纯函数, 便于单测)。

    只影响**上传启动顺序**(8 线程 worker 按清单顺序取任务), 不改变增量判定/状态语义;
    priority_rels 为空或全部命中不到时返回原清单(零行为变化)。
    """
    prio = {str(r) for r in (priority_rels or []) if str(r)}
    if not prio:
        return list(changed)
    return sorted(changed, key=lambda p: (str(p.relative_to(local_dir)) not in prio,
                                          str(p.relative_to(local_dir))))


def _incremental_upload(local_dir, glob_patterns, r2_prefix, state_name, *,
                        fingerprint=None, exclude_fn=None, checkpoint_every=0,
                        resume_on_stale_marker=False,
                        dry_run=None, label=None, on_fail=None, payload_validator=None,
force_verify_fn=None, confirmed_out=None,
                        partial_state_advance=False,
                        priority_rels=None, only_rels=None, gzip_compress=False):
    """通用增量上传引擎(2026-09-15 R2 上传增量化, 12 通道复用; 参数化 etf-hist 先例全套机制)。

    一次实现, 12 通道共用; 机制逐条继承 cmd_upload_etf_hist(scripts/upload_r2.py 先例):
      - 状态清单 data/.r2_<channel>_state.json 与数据同仓(untracked 不进 git), 结构
        {version, updated_at, mode, count, files:{rel:{size,md5}}, changed:[rel]};
        rel = 相对 local_dir 的路径(与 _upload_glob 的 rel 同口径, 便于 r2_key = r2_prefix/rel)。
      - 指纹: A 档整文件 md5(默认); B/C 档传 fingerprint 回调(结构化剔除)。size 字段按方案
        存双字段(结构对齐), 判定以 md5 为准(本地算 md5 快; 不做「size 快筛 + 上传后回填 md5」
        的 A/B 分叉优化, 少写抽象——见 .claude/skills/role-implementer §6.5(原 §6.5))。
      - 首跑/状态缺失或损坏 -> 自动退化全量; 每周日强制全量一次(防 R2 侧对象丢失/状态漂移);
        **例外(#253-c1)**: trade-sim / trade-sim-json / index 三通道的周日 full 落在白天禁窗
        (8:00-23:00)时延后到夜间/次日凌晨轮(白天轮走平日增量; 00:00-07:59 与 ≥23:00 放行 full),
        见本函数上方 _NIGHT_FULL_DEFER_CHANNELS 注释; **编码迁移轮不延后**(REV-1a, 见下);
        **进度因编码不符被丢弃的轮也不延后**(REV-3, 见下);
      - 存储编码(G15 2026-12-03): 状态清单与 checkpoint 都带 encoding 字段;
        「切开关 / 迁移轮被 kill 后切开关」等编码不一致场景一律忽略旧进度整轮重传,
        状态只在**目标编码整轮成功**后才改写 encoding(迁移轮/进度被忽略轮亦不参与周日
        白天延后), 杜绝「state 已写新编码、R2 仍是旧编码」的谎报;
      - 增量 0 待传=正常完成(不报错, 防 deploy 把「今天没变化」当失败告警);
      - 状态只在全部上传成功后 tmp+os.replace 原子写; 部分失败保持旧状态下次重传面更大
        —— 失败方向宁多传不漏传;
      - fail-closed 未确认态(2026-09-23 ①): 上传开始前写 .r2_<channel>_uploading.marker,
        正常结束(全成功写状态)删除; 进程中途被 kill(看门狗 TERM/KILL)marker 残留 → 下轮
        scan 发现 → 强制全量重传(fail-closed: 宁可多传一次, 不可假成功)。兼容旧状态文件
        (无 marker 不触发全量, 首跑/周日仍按原逻辑)。
      - 待传字节量行 R2_BYTES_TOTAL=<N>(③): 历史遗留(看门狗已换代 #174, 2026-10-05 改为
        停滞判据+低速判据+7200s 硬兜底, 不再按字节量估算 kill; 本行仅日志留痕无机器消费方)。
      - 层2 上传正确性对账: 本次 PUT 的 key 逐一 HEAD 取 ETag == 本地整文件 md5(_upload_glob
        verify_etag=True), 不一致记入 failed_rels(传上去的内容不对=失败, 触发调用方告警);
      - checkpoint_every>0 时启用分片 checkpoint 断点续传(fund-nav 模式, 治「超时 kill->状态
        缺失->下次更慢全量->再被 kill」恶性循环); checkpoint 落 data/.r2_<channel>_ckpt.json;
      - resume_on_stale_marker(可选, #360 2026-10-30, 默认 False=原行为): marker 残留时若存在
        **可用进度**(进度里指纹与当前一致), 按进度续传而不是整轮全量重传。只给「同一 channel
        有多个调用方共享 marker/state」的通道开(data-large: turnover 21:10 / async 21:31+),
        避免一方的失败被另一方继承成全量重传。默认 False 的通道行为逐字不变。
      - dry_run=True 只打印「将传 N/M」不 PUT(验收自测用)。
      - on_fail(可选, #204 2026-10-06): 回调 (ok, total, failed_rels) -> None, 仅在 ok!=total
        的失败分支、sys.exit(1) 之前调用一次 —— 给增量通道预留「失败 loud」发声点(此前引擎
        自身 exit 1 让调用方拿不到返回值, 无法在 cmd 层接 _notify_channel_upload_fail)。
        默认 None = 零行为变化(其余 11 个增量通道不传即维持原样); etf-score 传入 notify 回调。
- partial_state_advance(可选, 2026-11-30, 默认 False=原行为逐字不变): 部分失败时把
        **本轮 PUT+HEAD(ETag)已确认**的 rel 前进到状态清单, 并清掉 marker, 让下一轮只重试
        「本地已变但未确认」的那几个键。根因(2026-11-27 fund-nav 实测): 旧口径「任一失败整轮
        不写 state」+ marker 残留强制全量 ⇒ 3 个瞬时失败让 243 个已确认键次日重复全传, 且
        state 长期落后于 R2(243/256 md5 不一致)。安全边界: 只记录本轮校验通过的指纹;
        失败项本地指纹≠旧状态时从清单剔除(=下轮必重传), 本地指纹==旧状态时保留旧条目
        (=内容没变, R2 上是上一轮已确认的同一内容) —— 绝不把未确认内容记为已上传。
      - gzip_compress(2026-12-03 G15, 2026-12-04 推广批1; 默认 False = 明文通道逐字不变):
        由调用方传 `_channel_gzip_enabled(label)`(通道表 gzip 标记 × 总闸), 当前 trade-sim /
        trade-sim-json / lab / kelly-parts / kelly-parts-sdc。开启后每个文件本地 gzip
        (确定性 level=6 mtime=0)后以
        Content-Encoding: gzip 上传, 上游字节降到 ~7-12%; 状态指纹仍记**源文件** md5
        (内容语义不变), 状态文件带 encoding=gzip。开/关切换时若状态 encoding 与目标不符
        ⇒ 自动整轮迁移一次(明文↔gzip), 无需人工清状态。ETag 对账/备份减量按**压缩后**
        字节 md5 计算; 备份段对「R2 旧对象 == 明文源 md5」(仅换编码、内容相同)按
        equivalent_md5 跳过备份(可无损再生, 不增加恢复价值)。
      - priority_rels/only_rels(2026-11-30 批次2, 默认 None = 其余通道逐字不变):
        - priority_rels: 正常轮把这些 rel 排到待传清单最前(只影响启动顺序)。
        - only_rels: **定向重传**, 待传清单收窄为这些 rel(在 marker/周日/夜间延后等所有
          「changed 可能被撑回全集」分支之后收窄); 空集早退; 成功**不推进全量状态清单**
          (下一轮正常增量复核, 宁多传不漏传)。用于 nav_bucket 这类全受保护对象(其
          checkpoint 会被 protected 整体排除, 无法靠续传只补失败桶)。
    返回 (ok, total, failed_rels, uploaded_keys) —— 与 _upload_glob 同签名, 调用方照旧拿
    uploaded_keys 调 purge_cache(引擎不负责 purge, 各通道 purge 口径不同由通道函数自理)。"""
    from r2_safe_write import SafeWriter, UnsafeWrite, protected as _protected_key, PAIR as _OVERFIT_PAIR
    label = label or state_name
    local_dir = Path(local_dir)
    fingerprint = fingerprint or _file_md5
    state_path = STATIC_DIR.parent / "data" / state_name
    # 上传开始标记(fail-closed, 2026-09-23 ①假成功根治): 上传进程若在 PUT 中途被外部 kill
    # (看门狗超时 TERM/KILL), 状态文件不会写(引擎只在全成功后才写), 下轮只能基于上一轮状态
    # 判定增量——但若此前某轮状态文件已记录「新指纹」而 kill 发生在写入后的 R2 一致性验证之前,
    # 未真正落到 R2 的文件会被判「待传 0」永久跳过 → 静默缺口固化(9-23 事故: kelly-parts/
    # sdc-parts 共 27 个 R2 缺口 --dry-run 显示"待传 0")。上传开始前写 marker, 正常结束删除;
    # scan 发现残留 marker → 强制全量重传(fail-closed: 宁可多传一次, 不可假成功)。
    marker_path = state_path.with_name(state_name.replace("_state.json", "_uploading.marker"))
    if dry_run is None:
        dry_run = _DRY_RUN

    # 1. 收集文件(glob + exclude_fn + broken symlink 过滤), 与 _upload_glob 收集逻辑同口径
    files = []
    for pat in glob_patterns:
        files.extend(local_dir.glob(pat))
    files = sorted(set(files))
    if exclude_fn:
        before = len(files)
        files = [f for f in files if not exclude_fn(f)]
        excluded = before - len(files)
        if excluded:
            print(f"[{label}] 排除 {excluded} 个文件(exclude_fn)")
    broken = [f for f in files if not f.exists()]
    if broken:
        print(f"[{label}] ⚠ 跳过 {len(broken)} 个不存在/broken-symlink 文件(首个: {broken[0]})")
        files = [f for f in files if f.exists()]
    if not files:
        print(f"[{label}] ⚠ {local_dir} 下 {glob_patterns} 无匹配文件")
        return 0, 0, [], []
    all_json = sorted(files)

    # 2. 读状态(兼容 etf-hist/fund-nav 旧单字段格式, 归一化到 (size, md5))
    #    2026-12-03 G15: encoding 记录存储编码(缺省/旧状态 = identity 明文); 与本次目标编码
    #    不符时自动整轮迁移(gzip_compress 两通道专用, 其余通道恒 identity ⇒ 永不触发)。
    old_files = {}
    state_encoding = "identity"
    old_unverified_rounds = {}   # #462: 上轮遗留的 unverified 连续轮数(rel -> n)
    if state_path.exists():
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                st = json.load(f)
            if isinstance(st.get("files"), dict):
                old_files = st["files"]
            if isinstance(st.get("encoding"), str):
                state_encoding = st["encoding"]
            if isinstance(st.get("unverified_rounds"), dict):
                old_unverified_rounds = st["unverified_rounds"]
        except (OSError, ValueError):
            print(f"[{label}] ⚠ 状态清单损坏/不可读({state_path}), 退化为全量")
            old_files = {}
            old_unverified_rounds = {}
    want_encoding = "gzip" if gzip_compress else "identity"
    encoding_mismatch = bool(old_files) and state_encoding != want_encoding

    # 3. 指纹扫描 + 增量判定
    t0 = time.time()
    sigs = {}       # rel -> {size, md5}
    changed = []    # 待传文件(Path)
    for p in all_json:
        rel = str(p.relative_to(local_dir))
        try:
            sz = p.stat().st_size
        except OSError:
            continue
        md5 = fingerprint(p)
        sigs[rel] = {"size": sz, "md5": md5}
        old = _norm_state_val(old_files.get(rel))
        protected_pending = False
        if _protected_key(f"{r2_prefix}/{rel}") and not dry_run:
            try:
                prior = SafeWriter(globals()).load(f"{r2_prefix}/{rel}")
                protected_pending = bool(prior and (prior.get("pending_purge") or prior["state"] != "confirmed"))
            except (OSError, ValueError, UnsafeWrite):
                protected_pending = True  # 交逐键门拒绝，不拖累非关键对象。
        if protected_pending or old[1] is None or old[1] != md5 or (force_verify_fn is not None and force_verify_fn(p)):
            changed.append(p)

    if any(f"{r2_prefix}/{p.relative_to(local_dir)}" in _OVERFIT_PAIR for p in changed):
        changed = sorted(set(changed) | {p for p in all_json if f"{r2_prefix}/{p.relative_to(local_dir)}" in _OVERFIT_PAIR})
    # 2026-11-30 批次2: 上次失败桶优先补传(默认 None = 其余通道零行为变化)。
    if only_rels is None and priority_rels and changed:
        _prio = {str(r) for r in priority_rels if str(r)}
        _hits = sum(1 for p in changed if str(p.relative_to(local_dir)) in _prio)
        if _hits:
            changed = _prioritize_changed(changed, local_dir, _prio)
            print(f"[{label}] 失败桶优先补传: {_hits} 个排在待传清单最前")
    now = _now()                                      # 可注入冻结的运行时刻(§18 L51)
    today_weekday = now.weekday()                     # Monday=0 ... Sunday=6
    # 进度文件提前读一次(§4 复用同一份, 不再二次读盘): marker 判定必须先知道「有没有可用进度」。
    ckpt_path = None
    ckpt_files = {}
    ckpt_readable = True
    ckpt_encoding = None          # 进度条目对应的 R2 存储编码(None=旧版进度无字段)
    ckpt_encoding_ignored = False  # 进度编码与本次目标不符 ⇒ 已丢弃(日志/告警用)
    if checkpoint_every > 0:
        ckpt_path = state_path.with_name(state_name.replace("_state.json", "_ckpt.json"))
        ckpt_files, ckpt_readable, ckpt_encoding = _read_checkpoint(ckpt_path)
        if ckpt_files:
            # G15 返修 REV-1b: 进度只对「同一存储编码」有效。
            # 旧版进度无 encoding 字段:
            #   · 目标 gzip(gzip_compress=True) ⇒ 无从判定, 一律忽略重传;
            #   · 目标 identity ⇒ 按 identity 兼容(明文轮遗留的正常形态)。回滚/迁移轮
            #     (encoding_mismatch=True)由下方 `if encoding_mismatch: resumed_rels=set()`
            #     守卫兜底 —— 两道防线各管一条兼容路径, 互为备份。
            # 否则「gzip 迁移轮被 kill + 切回明文」时状态仍是 identity、目标也是 identity
            # (want==state, 不触发 encoding_mismatch), 但进度里那些文件在 R2 上其实是
            # gzip, 会被当成「已上传」提前收口(实传 0)。
            if ckpt_encoding is None:
                if gzip_compress:
                    ckpt_encoding_ignored = True
                    ckpt_files = {}
                else:
                    ckpt_encoding = "identity"
            elif ckpt_encoding != want_encoding:
                ckpt_encoding_ignored = True
                ckpt_files = {}
    # 指纹与当前仍一致 ⇒ 该文件在中断那轮确实 PUT 成功且 ETag 对账过(_upload_glob 的
    # on_success 只在成功分支回调), 可以放心从待传清单剔除。
    # (ckpt_files 已在上面按存储编码过滤: 编码不符的旧进度已丢弃。)
    resumed_rels = {rel for rel, md5 in ckpt_files.items()
                    if rel in sigs and md5 == sigs[rel]["md5"]
                    and not _protected_key(f"{r2_prefix}/{rel}")}
    # 存储编码迁移(明文↔gzip)是**全部文件都要重传**的一轮: 进度里同指纹的条目来自
    # 另一种编码的那一轮, 不能当「本轮已传」。否则切开关时若残留完整进度, 会走
    # 「进度显示全部已上传完成」提前收口, 实际 R2 仍是旧编码对象而状态被改成新编码。
    # 主要防线已是 checkpoint 的 encoding 字段过滤(上方); 这里保留一层, 兜「旧版进度
    # 无 encoding 字段 + 明文通道」这种兼容路径(见上方 ckpt_encoding is None 分支)。
    if encoding_mismatch:
        resumed_rels = set()
    marker_stale = marker_path.exists()
    # #360(2026-10-30): resume_on_stale_marker=True 的通道, marker 残留时由「无条件罚全量」
    # 改为「有可用进度就按进度续传」—— 同一 channel 有多个调用方共享 marker 与 state 时
    # (data-large: turnover 21:10 / async 21:31+), 一方失败留下的 marker 不该让另一方的
    # 下一轮整轮重传(10-27~10-29 连续三天全量即此路径)。
    # 无进度 / 进度损坏 ⇒ 仍全量(fail-closed 不削弱); 未开本开关的通道行为逐字不变。
    # 周日(weekday==6)是每周一次的「全量校验」——哪怕残留 marker + 完整进度(上一轮其实已传完
    # 全部文件), 也不许用续传把这一轮整轮跳过, 否则周日的全量校验会被静默取消。
    _sunday_no_resume = (today_weekday == 6 and resume_on_stale_marker and bool(resumed_rels))
    marker_resume = bool(marker_stale and resume_on_stale_marker and resumed_rels
                         and not _sunday_no_resume)
    _ckpt_usable_n = len(resumed_rels)                # 日志用(下面周日分支会清空 resumed_rels)
    if marker_stale:
        if marker_resume:
            print(f"[{label}] ⚠ 检测到上次上传未正常结束({marker_path.name}), "
                  f"但有可用进度 {len(resumed_rels)} 个 → 按进度续传(只补未完成)")
        elif _sunday_no_resume:
            print(f"[{label}] ⚠ 检测到上次上传未正常结束({marker_path.name}), "
                  f"有可用进度 {_ckpt_usable_n} 个, 但今天是周日 → 仍强制全量"
                  f"(周日每周一次的全量校验, 不给续传开口子)")
        elif ckpt_encoding_ignored and resume_on_stale_marker:
            print(f"[{label}] ⚠ 检测到上次上传未正常结束({marker_path.name}), "
                  f"进度来自另一存储编码({ckpt_encoding or '未知(旧版进度)'} != 目标 "
                  f"{want_encoding}) → 已忽略旧进度, 强制全量重传(防把另一种编码的已传"
                  f"文件当本轮已传, fail-closed)")
        elif resume_on_stale_marker:
            print(f"[{label}] ⚠ 检测到上次上传未正常结束({marker_path.name}), 无可用进度"
                  f"({'进度文件损坏/不可读' if not ckpt_readable else '无进度文件'}), "
                  f"强制全量重传(fail-closed)")
        else:
            print(f"[{label}] ⚠ 检测到上次上传未正常结束({marker_path.name}), 强制全量重传(fail-closed)")
    # 周日全量校验必须真全量: 开了 resume_on_stale_marker 的通道(data-large)在周日不认进度,
    # 否则后面的「checkpoint 命中就剔除」会把 changed 剔空(完整进度 ⇒ 实传 0), 周日校验白跑。
    if today_weekday == 6 and resume_on_stale_marker:
        resumed_rels = set()
    incr_changed = list(changed)                      # 指纹增量集(force_full 覆盖前留存, 延后分支用)
    force_full = ((not old_files) or today_weekday == 6 or (marker_stale and not marker_resume)
                  or encoding_mismatch)
    if marker_stale and not marker_resume:
        # 周日撞上残留 marker + 完整进度: full 的来源是「周日全量校验」而不是「上次中断」,
        # 点名避免日志误导(只影响开了 resume_on_stale_marker 的通道的周日分支)。
        mode = "周日强制全量(残留进度不续传)" if _sunday_no_resume else "上次上传中断强制全量"
    elif marker_resume:
        mode = "上次中断按进度续传"
    elif encoding_mismatch:
        mode = f"存储编码迁移全量({want_encoding})"
    elif today_weekday == 6 and old_files:
        mode = "周日强制全量"
    elif not old_files:
        mode = "首次/无状态全量"
    else:
        mode = "增量"
    if encoding_mismatch:
        print(f"[{label}] 状态存储编码 {state_encoding} != 目标 {want_encoding} "
              f"(R2_TRADESIM_GZIP 切换) → 本轮整轮迁移(仅一次, 之后回到增量); "
              f"迁移轮不参与周日白天 full 延后(码状态必须与 R2 一次对齐, 延后会留下"
              f"「state 已改、R2 仍是旧编码」的谎报)")
    if force_full:
        changed = list(all_json)

    # #253-c1: 周日白天禁窗(8:00-23:00)这三通道的 full 延后到夜间/次日凌晨轮(常量注释见本函数上方)。
    # 覆盖「周日强制全量」与「上次上传中断强制全量(marker 残留)」两种 full 来源(任务书口径);
    # 首次/无状态全量(old_files 空)不延后 —— 它走 export-guard L3 拦截 + 告警原路, 保持原状。
    # G15 返修 REV-1a: **编码迁移轮(encoding_mismatch)也不延后** —— 延后分支
    # 会走平日增量(只传内容变化文件), 但收尾 _save_state 仍会写目标编码 ⇒ state 谎报
    # 「R2 已全部换成新编码」而实际只换了少数, 同链 verify-r2 会误判大量不一致并补传。
    # 迁移体积可控(gzip 首轮 ~20/49MiB; 回滚到明文 ~205/378MB, 手工触发的低频事件),
    # 一次跑完换账目一致, 优先于白天禁窗。
    # G15 批5复审 REV-3: **进度因编码不符被整份丢弃(ckpt_encoding_ignored)时同样不延后** ——
    # 场景「gzip 迁移轮被 kill(R2 上已部分/全部是 gzip)+ 切回明文 + 内容未变」: state 与目标
    # 都是 identity(want==state ⇒ encoding_mismatch 不触发), 但进度来自 gzip 那轮已被丢弃
    # (resumed_rels 空 ⇒ force_full 由「周日 / marker 残留」给出)。若此时再延后成平日增量,
    # 内容未变 ⇒ 待传 0, 收尾 _save_state 仍写 identity ⇒ state 谎称「R2 已是明文」而 R2
    # 仍是 gzip。延后与否的分界是「本轮有没有可用的同编码账目」, 不是 full 的来源。
    if (force_full and old_files and today_weekday == 6 and not encoding_mismatch
            and not ckpt_encoding_ignored
            and _NIGHT_FULL_DEFER_FROM_HOUR <= now.hour < _NIGHT_FULL_DEFER_HOUR
            and label in _NIGHT_FULL_DEFER_CHANNELS):
        print(f"[{label}] ⏸ 周日白天({_NIGHT_FULL_DEFER_FROM_HOUR}:00-{_NIGHT_FULL_DEFER_HOUR}:00)"
              f"大批量 full 延后夜间/凌晨轮: "
              f"当前 {now:%Y-%m-%d %H:%M}, full 原因为「{mode}」; 本轮改按平日增量逻辑走"
              f"(待传 {len(incr_changed)}/{len(all_json)}, 与 full 相比少传 "
              f"{len(all_json) - len(incr_changed)} 个内容未变化文件), "
              f"full 延迟到夜间/次日凌晨轮再执行(禁窗 {_NIGHT_FULL_DEFER_FROM_HOUR}:00-"
              f"{_NIGHT_FULL_DEFER_HOUR}:00, 窗口外首轮即恢复 full)"
              f"(依据 docs/ops/watchdog-tradesim-slowkill-20261011.md §5-c1)")
        force_full = False
        changed = incr_changed
        mode = f"增量(周日白天 full 延后到夜间/凌晨轮)"

    # 批次2 返修(P1-1): only_rels = **真·只传指定失败桶**。
    # 位置必须在 marker/周日/夜间延后等所有「changed 可能被覆盖成全集」分支**之后**
    # (否则残留 marker 的 fail-closed 全量会把收窄结果重新撑回全集), 且在
    # `if not changed`/导出守卫/dry-run 之前(空集要早退, 不能写状态或落 marker)。
    # 背景: nav_bucket 全部是 SafeWriter 受保护对象, checkpoint 的 resumed_rels 会把受保护
    # 对象整体排除(r2_safe_write.protected), 所以「重试靠 checkpoint 只补失败桶」不成立。
    # 受保护语义不变(每个桶仍走 SafeWriter 覆盖前备份/逐键门), 只是本轮不重新 PUT 已成功桶。
    # 本轮成功**不推进全量状态清单**(见成功分支), 下轮正常增量再复核一次(宁多传不漏传不变)。
    if only_rels is not None:
        _only = {str(r) for r in only_rels if str(r)}
        changed = [p for p in changed if str(p.relative_to(local_dir)) in _only]
        print(f"[{label}] 仅重传指定失败桶: 待传 {len(changed)} 个(指定 {len(_only)} 个)")
        if not changed:
            print(f"[{label}] ✓ 指定失败桶均无需重传(已是最新或已不存在)")
            return 0, 0, [], []

    _n_progress = sum(1 for p in changed if str(p.relative_to(local_dir)) in resumed_rels)
    # 只有**真正按进度续传**(marker 残留 + 可用进度 ⇒ marker_resume 为真)时才点名「跳过」
    # —— 全量路径(force_full, changed 被覆盖成全集)里 progress 只是「稍后会被剔掉的旧进度」,
    # 若也写「本次待传 24/24(…含 20 个跳过)」就自相矛盾(10-30 收口: 这几天正靠这行日志
    # 定位事故, 不能误导)。其余通道(未开 resume_on_stale_marker)保持改前原文, 逐字不变。
    _unchanged_n = len(all_json) - len(changed)
    if marker_resume and _n_progress:
        _skip_desc = (f"其余 {_unchanged_n} 个未传, "
                      f"含断点续传已完成 {_n_progress} 个跳过")
    elif force_full and resume_on_stale_marker:
        # data-large 的全量路径不出现「跳过」字样: 本轮待传=全集, 没有任何文件被跳过。
        _skip_desc = f"其余 {_unchanged_n} 个未传"
    else:
        _skip_desc = f"其余 {_unchanged_n} 个内容未变化跳过"
    print(f"[{label}] 模式={mode} 本次待传 {len(changed)}/{len(all_json)}({_skip_desc})")
    # B-0(2026-10-23): 指纹扫描段耗时(纯日志; data-large 之外不输出)
    _phase_timing(label, "fingerprint", t0, f"files={len(all_json)} pending={len(changed)}")

    def _save_state(sig_map, run_mode, changed_rels, unverified_rounds=None):
        """原子写状态清单(tmp + os.replace); 仅在上传全部成功后调用。
        状态重建为本次扫描全集, 本地已删除条目自然剔除(R2 残留旧 key 无害, 不做删除)。
        changed 字段记录本次实际待传 rel 清单, 供 verify-r2 平日对账「当日增量通道的 key」。
        #462: unverified_rounds(rel -> 连续未确认轮数)非空时写入 —— verify-r2 平日据此
        无条件把这些 key 并入对账清单(优先对账); 键被确认后清零不写(正常轮状态文件逐字不变)。"""
        new_state = {
            "version": 1,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "mode": run_mode,
            "count": len(sig_map),
            "files": sig_map,
            "changed": changed_rels,
        }
        # 2026-12-03 G15: 只有 gzip 通道写 encoding(gzip); 明文通道不写 ⇒ 其他通道状态文件
        # 逐字不变, 且旧状态缺该字段 = 明文(向后兼容)。
        if gzip_compress:
            new_state["encoding"] = "gzip"
        if unverified_rounds:
            new_state["unverified_rounds"] = unverified_rounds
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = state_path.with_name(state_path.name + ".tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(new_state, f, ensure_ascii=False, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, state_path)

    if not changed:
        elapsed = time.time() - t0
        print(f"[{label}] ✓ 全部 {len(all_json)} 个内容未变化, 无需上传, 耗时 {elapsed:.1f}s")
        if dry_run:
            print(f"[{label}] [dry-run] 无待传文件")
        else:
            _save_state(sigs, mode, [], unverified_rounds=old_unverified_rounds or None)
            # 本轮完整结束: 清残留 marker; 进度文件此时也无意义(全部已是最新), 一并清掉,
            # 防陈旧进度文件长期滞留(#360: 进度只剩「路由是否有进度」这一个用途)。
            for _p in ((marker_path, ckpt_path) if ckpt_path is not None else (marker_path,)):
                try:
                    _p.unlink(missing_ok=True)
                except OSError:
                    pass
        _phase_timing(label, "total", t0)   # B-0: 无待传也在总耗时段收口
        return 0, 0, [], []

    changed_rels = [str(p.relative_to(local_dir)) for p in changed]

    # ---- export-guard L3 (2026-10-03): 无状态/首次全量默认 dry-run + 告警 ----
    # 根治「本机状态文件缺失 → 无状态全量覆盖线上」事故链路(docs/ops/local-export-overwrote-r2-incident)。
    # 仅拦「首次/无状态全量」(not old_files); 周日设计内全量(weekday==6 且 old_files 有)与
    # 上次中断强制全量(marker_stale)不受影响。显式 ALLOW_FULL_UPLOAD=1 才真传(首次上线人工放行一次)。
    if mode == "首次/无状态全量" and not dry_run and os.environ.get("ALLOW_FULL_UPLOAD") != "1":
        print(f"[{label}] ⚠ 无状态全量被拦(export-guard L3): 状态文件 {state_path.name} 缺失/损坏, "
              f"拒绝直接全量上传 {len(changed)} 个 key(防本机旧树覆盖线上)。\n"
              f"  确认安全需显式 ALLOW_FULL_UPLOAD=1 重跑(首次上线通道人工放行一次)。",
              file=sys.stderr)
        print(f"[{label}] [dry-run] 将上传 {len(changed)}/{len(all_json)} 个文件(不 PUT):", file=sys.stderr)
        for rel in changed_rels:
            print(f"  - {r2_prefix}/{rel}", file=sys.stderr)
        # 告警(层4 链): 状态文件缺失通常是异常信号, 通知管理员人工确认。
        try:
            sys.path.insert(0, str(ROOT / "scripts"))
            import notify  # noqa: E402
            _dedup_key = "full_upload_blocked_" + label
            if not notify.check_dedup(_dedup_key, 1800):
                notify.send(
                    "[告警] 无状态全量上传被拦(export-guard L3)",
                    f"upload_r2.py {label}: 状态文件 {state_path.name} 缺失/损坏, 已拒绝全量上传 "
                    f"{len(changed)} 个 key。请确认是首次上线还是异常(本机误跑/状态丢失), "
                    f"确认安全后 ALLOW_FULL_UPLOAD=1 重跑放行一次。",
                    from_prefix="[告警]",
                )
                notify.update_dedup(_dedup_key)
        except Exception as _e:
            print(f"⚠ notify 告警发送失败(不阻塞): {_e}")
        sys.exit(1)

    # 待传字节量 R2_BYTES_TOTAL=<N>(③ 历史遗留): 看门狗已换代 #174(2026-10-05)为停滞判据+
    # 低速判据+7200s 硬兜底, 不再按字节量估算 kill(见 r2_upload_async.sh run_r2_upload 注释)。
    # 本行仅日志留痕供人工查看, 无机器消费方。dry-run 也打印供人工校验。
    total_pending = sum(p.stat().st_size for p in changed if p.exists())
    print(f"[{label}] R2_BYTES_TOTAL={total_pending}")

    if dry_run:
        print(f"[{label}] [dry-run] 将传 {len(changed)}/{len(all_json)} 个文件(不 PUT):")
        for rel in changed_rels:
            print(f"  - {r2_prefix}/{rel}")
        return len(changed), len(changed), [], []

    # 上传开始标记: 正常结束(_save_state)时删除; 中途被 kill(看门狗/系统)则残留。
    # 残留后的处置: 未开 resume_on_stale_marker 的通道仍强制全量(本注释原口径, 对它们准确);
    # data-large 已被续传取代 —— 有可用进度按进度续传、无进度/进度损坏才全量, 详见 §3
    # marker 判定处的 #360 注释(本函数 marker_resume 一带)。周日例外: 仍强制全量(全量校验)。
    try:
        marker_path.parent.mkdir(parents=True, exist_ok=True)
        marker_path.write_text(time.strftime("%Y-%m-%dT%H:%M:%S") + f" pid={os.getpid()}", encoding="utf-8")
    except OSError as e:
        print(f"[{label}] ⚠ 上传标记写入失败({e})", file=sys.stderr)

    # 4. checkpoint 续传(checkpoint_every>0, fund-nav 模式)
    #    进度文件已在上面(§3 marker 判定前)读过一次, 这里只装配落盘器 + 剔除已完成文件。
    if ckpt_path is not None:

        def _save_ckpt(done_map):
            """checkpoint 原子写(tmp + fsync + rename), 崩溃不留半截。"""
            ckpt_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = ckpt_path.with_name(ckpt_path.name + f".tmp.{os.getpid()}")
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    # encoding(2026-12-03 G15 返修 REV-1b): 记录本轮实际存储编码, 读回时
                    # 与目标编码不符 ⇒ 旧进度整份忽略重传(见 _read_checkpoint 调用处)。
                    json.dump({"version": 1,
                               "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                               "encoding": want_encoding,
                               "count": len(done_map),
                               "files": done_map}, f, ensure_ascii=False, sort_keys=True)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, ckpt_path)
            except OSError:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise

        if ckpt_files:
            # 上次中断的 checkpoint 里, 指纹与当前仍一致的文件视为已传成功, 从待传清单剔除
            # (resumed_rels 已在 §3 按 sigs 算好, 覆盖全集; changed ⊆ 全集, 直接按成员判定)。
            resumed_here = [p for p in changed if str(p.relative_to(local_dir)) in resumed_rels]
            changed = [p for p in changed if str(p.relative_to(local_dir)) not in resumed_rels]
            if resumed_here:
                print(f"[{label}] ↩ 断点续传: checkpoint 命中 {len(resumed_here)} 个已上传(跳过), "
                      f"本次实传 {len(changed)} 个")
            if not changed:
                # 边界: 中断那轮其实已把整批传完(只差收尾写状态)。此时不能进 _upload_glob
                # (total=0 会被判「无文件可传」并 exit 1 = 假失败), 直接按完成收口:
                # 进度里的条目都是 PUT 成功 + ETag 对账过的, 可据此写状态、清 marker 与进度。
                print(f"[{label}] ✓ 进度显示全部 {len(all_json)} 个已上传完成, 无需重传")
                _save_state(sigs, mode, changed_rels)
                for _p in (marker_path, ckpt_path):
                    try:
                        _p.unlink(missing_ok=True)
                    except OSError:
                        pass
                _phase_timing(label, "total", t0)
                return 0, 0, [], []

    # 5. 上传(only_files + 8 线程 + 层2 ETag 对账)
    done_map = dict(ckpt_files)   # 继承旧 checkpoint, 累积本次新成功
    since_ckpt = 0

    # ---- export-guard L5 (2026-10-03): 真 PUT 前, 将被覆盖的既有 R2 key 先备份到备份桶 ----
    # (§25 备份先于覆盖机制化; 事故恢复现场依赖备份)。#237(2026-10-10)起备份实现 =
    # 客户端中转(GET 老账号源 → 校验 → PUT 新账号备份桶 → 回读校验),不再是服务端 COPY。
    # 关键键已由 SafeWriter 独立逐键阻断；以下仅非关键键保持
    # 第一阶段(#237 §4.4)保持「失败不阻断上传」——只把 failed 计数 + 样本写结构化日志,
    # 供观测(pre-upload 真实成功率)+ check_preupload_backup.py 巡检消费;
    # C 级 fail-fast 阻断须待 A 观测 ≥1 交易日 failed≈0 后由用户拍板再开。
    # 2026-10-05 并行化+减量(#176): 传 {r2_key: 本地 md5} 让备份函数对「R2 已有且指纹未变」
    # 的 key 跳过(覆盖无损失), 只备份真正将被覆盖不同内容的 key。
    _backup_started_at = time.time()   # B-0(2026-10-23): 备份段耗时起点(纯日志)
    # 2026-12-03 G15: gzip 通道的「将传指纹」= 压缩字节 md5(R2 对象 ETag 按它算);
    # 同时给 equivalent_md5(明文源 md5), 让「仅换编码、内容不变」的旧对象跳过备份
    # (内容可从本地源无损再生, 备份不增加恢复价值; 真内容变更照常备份)。
    _bk_payload_md5 = {}
    _bk_equiv_md5 = {}
    for p in changed:
        _bk_key = f"{r2_prefix}/{p.relative_to(local_dir)}"
        if _protected_key(_bk_key):
            continue
        _rel = str(p.relative_to(local_dir))
        if gzip_compress:
            _bk_payload_md5[_bk_key] = hashlib.md5(_gzip_bytes(p.read_bytes())).hexdigest()
            _bk_equiv_md5[_bk_key] = sigs[_rel]["md5"]
        else:
            _bk_payload_md5[_bk_key] = sigs[_rel]["md5"]
    try:
        _bc, _bs, _bf, _bsamples = _backup_overwritten_keys(
            _bk_payload_md5, label, equivalent_md5_map=_bk_equiv_md5)
        print(f"[{label}] 备份完成 copied={_bc} skipped={_bs} failed={_bf}", flush=True)
        _phase_timing(label, "preupload_backup", _backup_started_at,
                      f"copied={_bc} skipped={_bs} failed={_bf}")
    except Exception as _e:  # noqa: BLE001
        print(f"[{label}] ⚠ 覆盖前备份异常(不阻断): {_e}", file=sys.stderr)
        print(f"[{label}] 备份完成 copied=0 skipped=0 failed=-1", flush=True)
        _phase_timing(label, "preupload_backup", _backup_started_at,
                      "copied=0 skipped=0 failed=-1")

    def _on_success(f, rel):
        nonlocal since_ckpt
        done_map[str(rel)] = confirmed_signatures.get(str(rel), sigs[str(rel)])["md5"]
        since_ckpt += 1
        if checkpoint_every > 0 and since_ckpt >= checkpoint_every:
            _save_ckpt(done_map)
            since_ckpt = 0

    confirmed_signatures = {}
    confirmed_lock = threading.Lock()

    def _confirm_sent_payload(f, rel, size, md5, sha256):
        # Called inside the worker's key critical section, after successful PUT/HEAD.
        with confirmed_lock:
            confirmed_signatures[rel] = {"size": size, "md5": md5}
            if confirmed_out is not None:
                confirmed_out[rel] = {"size": size, "sha256": sha256}

    _upload_started_at = time.time()   # B-0(2026-10-23): 上传段耗时起点(纯日志)
    _unverified = set()   # #462: 本轮「PUT 200 但 HEAD 未确认」的 rel 名单(见 _upload_glob)
    upload_options = {"only_files": changed,
                      "on_success": _on_success if checkpoint_every > 0 else None,
                      "verify_etag": True,
                      "unverified_out": _unverified}
    if gzip_compress:
        upload_options["gzip_compress"] = True
    if any(_protected_key(f"{r2_prefix}/{p.relative_to(local_dir)}") for p in changed):
        upload_options["on_payload_confirmed"] = _confirm_sent_payload
    if payload_validator is not None:
        upload_options.update(
            verify_before_put=force_verify_fn is not None,
            on_payload_confirmed=_confirm_sent_payload,
            payload_validator=lambda f, payload: payload_validator(f, payload)
            and sigs[str(f.relative_to(local_dir))] ==
            {"size": len(payload), "md5": hashlib.md5(payload).hexdigest()})
    ok, total, failed_rels, uploaded_keys = _upload_glob(
        local_dir, glob_patterns, r2_prefix, **upload_options)
    _phase_timing(label, "upload", _upload_started_at, f"ok={ok} total={total}")   # B-0
    elapsed = time.time() - t0
    if total == 0:
        sys.exit(f"[{label}] 无文件可传: {local_dir}")
    print(f"[{label}] ✓ 上传完成 {ok}/{total}, 耗时 {elapsed:.1f}s "
          f"(较全量少传 {len(all_json) - total} 个)")
    _phase_timing(label, "total", t0)   # B-0: 总耗时段收口(失败分支也会走到, 便于定位)

    if ok != total:
        # 失败也把已成功部分刷进 checkpoint(下轮续传), 但 state 默认保持旧值不写 —— 宁多传不漏传。
        if ckpt_path is not None:
            try:
                _save_ckpt(done_map)
            except OSError as e:
                print(f"[{label}] ⚠ checkpoint 落盘失败({e}), 下轮将从断点前续传")
        # 2026-11-30 账目对齐(仅 partial_state_advance 通道, 现为 fund-nav):
        # 已 ETag 确认的成功项先并入状态; 失败项本地指纹≠旧状态 ⇒ 从清单剔除(下轮必重传),
        # 本地指纹==旧状态 ⇒ 保留旧条目(内容没变, R2 上是上一轮已确认的同一内容)。
        # 前提 old_files 非空(首次/无状态全量不在此记半份状态 —— 防绕过 export-guard L3;
        # 显式 ALLOW_FULL_UPLOAD=1 人工放行时允许记, 避免每轮都要人工 override)。
        if partial_state_advance and not dry_run and (old_files or os.environ.get("ALLOW_FULL_UPLOAD") == "1"):
            failed_set = set(failed_rels) | _unverified   # #462: HEAD 未确认视同失败(不入账, 下轮重传)
            partial = {}
            for rel, sig in sigs.items():
                if rel in failed_set and _norm_state_val(old_files.get(rel))[1] != sig["md5"]:
                    continue
                partial[rel] = sig
            # 全灭保护: 本轮没有任何可入账项(例如状态全旧 + 全部失败) ⇒ 不写状态。
            # 写空 state 会被下一轮当成「无状态全量」触发 export-guard L3 拦截/人工 override,
            # 比保留旧状态 + marker(下轮全量重试)更糟。
            if not partial:
                print(f"[{label}] 无任何已确认项可入账, 保留旧 state + marker(下轮全量重试)", file=sys.stderr)
            else:
                try:
                    _new_rounds_partial = {r: old_unverified_rounds.get(r, 0) + 1 for r in _unverified}
                    _save_state(partial, mode + "(部分成功, 仅前进已确认项)", changed_rels,
                                unverified_rounds=_new_rounds_partial or None)
                    print(f"[{label}] 部分失败但已前进状态: 确认 {len(changed_rels) - len(failed_set)} 个, "
                          f"状态记录 {len(partial)} 个(失败/未确认项 {len(failed_set)} 个下轮重试)")
                    try:
                        marker_path.unlink(missing_ok=True)   # 已确认项均已入账, marker 不再需要强制全量
                    except OSError:
                        pass
                except OSError as e:
                    print(f"[{label}] ⚠ 部分状态落盘失败({e}), 保持旧 state + marker(下轮全量)", file=sys.stderr)
        print(f"FAILED_FILES: {', '.join(failed_rels)}")
        if on_fail is not None:
            try:
                on_fail(ok, total, failed_rels)
            except Exception as _e:  # noqa: BLE001
                print(f"[{label}] ⚠ on_fail 失败告警回调异常(不阻塞): {_e}", file=sys.stderr)
        sys.exit(1)

    if payload_validator is not None:
        if set(confirmed_signatures) != set(changed_rels):
            sys.exit("missing sent-payload confirmation; state not advanced")
        sigs.update(confirmed_signatures)
    sigs.update({rel: value for rel, value in confirmed_signatures.items()
                 if _protected_key(f"{r2_prefix}/{rel}")})
    # ---- #462(2026-12-29): unverified 键不前推 state(根治 PUT 假成功固化链) ----
    # 本轮 ok==total, 但 _unverified 个 key「PUT 200 而 HEAD 未确认」。旧代码把全部本地新
    # 指纹写进 state ⇒ 下轮「待传 0」永久跳过(12-28 158078 假成功固化, RCA §3.1)。改为:
    # 这些键保留旧条目(无旧条目则剔除) ⇒ 下轮本地 md5 != state md5 必重传对账;
    # 连续轮数 unverified_rounds ≥2 才升级一条告警(单轮 HEAD 抖动零告警, 不误报)。
    if _unverified:
        for _uv in _unverified:
            _old_uv = _norm_state_val(old_files.get(_uv))
            sigs.pop(_uv, None)
            if _old_uv[1] is not None:
                sigs[_uv] = {"size": _old_uv[0], "md5": _old_uv[1]}
        print(f"[{label}] ⚠ {len(_unverified)} 个 key PUT 后 HEAD 未确认(unverified), "
              f"state 保留旧指纹, 下轮重传对账: {_fmt_name_list(sorted(_unverified))}", file=sys.stderr)
    _new_rounds = {r: old_unverified_rounds.get(r, 0) + 1 for r in _unverified}
    if only_rels is None:
        _save_state(sigs, mode, changed_rels, unverified_rounds=_new_rounds or None)
    else:
        # 失败桶补传成功: 本轮只复核/补传了失败桶, **不把未复核的其他桶一并记为最新**
        # (引擎的全量 state 写只属于「整轮成功」)。下一轮正常增量会再复核一次
        # (宁多传不漏传语义不变); 避免把「只在第一轮成功、本轮未复核」的桶误标成最新。
        print(f"[{label}] 失败桶重传成功; 状态清单本轮不推进(下轮正常增量复核)")
    if _new_rounds and any(n >= 2 for n in _new_rounds.values()):
        # 连续≥2轮未确认 = 单纯 HEAD 抖动概率极低, 通道性异常候选 → 升级一条告警(dedup 6h)。
        _names = ", ".join(f"{r}({n}轮)" for r, n in sorted(_new_rounds.items()) if n >= 2)
        print(f"[{label}] ⚠ unverified 连续≥2轮未确认: {_names}", file=sys.stderr)
        try:
            sys.path.insert(0, str(ROOT / "scripts"))
            import notify  # noqa: E402
            _dedup_key = "r2_unverified_persist_" + label
            if not notify.check_dedup(_dedup_key, 21600):
                _notify_result = notify.send(
                    "[告警] R2 上传连续两轮 HEAD 未确认(unverified)",
                    f"upload_r2.py {label}: 以下 key 连续≥2轮 PUT 返回 200 但 HEAD 对账取不到"
                    f"ETag: {_names}。\n疑似上传未生效或对账通道异常; 已强制下轮重传对账"
                    f"(state 保留旧指纹不前推)。连续多轮未确认请人工排查"
                    f"(见 docs/ops/r2-channel-rca-20261229.md)。",
                    from_prefix="[告警]",
                    ledger_key=_dedup_key,
                )
                if _verify_r2_notification_handled(_notify_result):
                    notify.update_dedup(_dedup_key)
        except Exception as _e:
            print(f"⚠ notify 告警发送失败(不阻塞): {_e}")
    try:
        marker_path.unlink(missing_ok=True)   # 全量成功 → 上传标记使命结束
    except OSError:
        pass
    if ckpt_path is not None:
        try:
            ckpt_path.unlink(missing_ok=True)  # 全量完成, checkpoint 使命结束清理
        except OSError:
            pass

    return ok, total, failed_rels, uploaded_keys


def _sync_nav_state_from_recovered(confirmed):
    """journal 恢复成功后, 把 nav_bucket/ 键回写进 .r2_fund_nav_state.json(2026-11-30 P3-3)。

    背景(体检 c.md P3-3): R2 nav_bucket 与本地逐位一致, 但 `.r2_fund_nav_state.json` 有
    243/256 md5 不一致 —— 根因是「失败轮不写 state」+「recover-protected 从 journal 逐键
    恢复后也不回写 state」。前者由 _incremental_upload(partial_state_advance=True) 收口,
    后者由本函数收口: 恢复确认的桶同步进状态账目, 下一轮增量不再把已恢复键当「待传」。

    confirmed: [(key, sha256)] 本轮 SafeWriter.recover 后 state=confirmed 的键。
    安全边界: 只同步「R2 对象 sha256 == 本地当前文件 sha256」的桶(证明状态 md5 对应的就是
    R2 内容); 本地已变/文件缺失一律跳过, 交下一轮正常增量上传 —— 绝不凭日志写未核对的指纹。
    状态文件不存在时不新建(防绕过 export-guard L3 的「无状态全量」拦截)。返回回写条数。
    """
    pairs = [(k, s) for k, s in confirmed if str(k).startswith("nav_bucket/") and s]
    if not pairs:
        return 0
    state_path = STATIC_DIR.parent / "data" / ".r2_fund_nav_state.json"
    if not state_path.exists():
        print("[nav-state] 状态文件不存在, 跳过 journal 恢复账目同步(留待正常增量建账)")
        return 0
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError) as e:
        print(f"[nav-state] ⚠ 状态文件损坏, 跳过同步: {e}", file=sys.stderr)
        return 0
    files = state.get("files") if isinstance(state.get("files"), dict) else {}
    nav_dir = STATIC_DIR / "data" / "nav_bucket"
    synced = 0
    for key, sha in pairs:
        rel = key[len("nav_bucket/"):]
        try:
            raw = (nav_dir / rel).read_bytes()
        except OSError:
            continue
        if hashlib.sha256(raw).hexdigest() != sha:
            print(f"[nav-state] {rel} 本地内容已变(≠恢复的 R2 对象), 跳过同步, 下轮增量重传")
            continue
        files[rel] = {"size": len(raw), "md5": hashlib.md5(raw).hexdigest()}
        synced += 1
    if not synced:
        return 0
    state["files"] = files
    state["count"] = len(files)
    state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    state["reconciled_at"] = state["updated_at"]
    state["reconcile_source"] = "recover-protected"
    tmp = state_path.with_name(state_path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, state_path)
    print(f"[nav-state] journal 恢复账目同步: {synced} 个桶回写 state(共 {len(files)})")
    return synced


def cmd_upload_trade_sim():
    """上传 static-site/trade_sim_*.html 到 R2 trade_sim/ 前缀。

    R2 key = trade_sim/trade_sim_{id}.html（保留原文件名）。
    前端 href 实际走 Worker /r2/ 代理: https://ss.fx8.store/r2/trade_sim/trade_sim_{id}.html
    (app.js:9252/31611)。Worker 方案B 会先把预压缩 gzip 解开再回给浏览器(2026-12-02);
    2026-12-03 G15 实测经该路径 br/gzip/identity 三形态取回均为同一份明文 HTML。
    #212(2026-10-07): 失败 loud 化(on_fail → _notify_channel_upload_fail, 见 _channel_on_fail);
    此前该通道失败只被 deploy 链「全池抽 20 文件」概率性兜底, 用户侧静默。
    """
    # simulate_trade.py 按 __file__ 写 ROOT(trade/)static-site/trade_sim_*.html,
    # REPO=trade-data 时 trade-data/static-site/ 可能无 trade_sim_*.html,回退 ROOT。
    ts_dir = STATIC_DIR
    # 方案3:any() 判断用 exists() 过滤,避免 broken symlink 误判"有文件"不回退 ROOT。
    # glob 把 broken symlink 也算匹配(返回 symlink Path 对象),any() 为 True 不回退;
    # 用 exists()(对 broken symlink 返回 False)判断是否真有可上传文件。
    if not any(f.exists() for f in ts_dir.glob("trade_sim_*.html")):
        ts_dir = ROOT / "static-site"
    if not any(f.exists() for f in ts_dir.glob("trade_sim_*.html")):
        sys.exit(f"无 trade_sim html: {ts_dir}/trade_sim_*.html")
    # 失败时引擎内部已 print FAILED_FILES + exit 1
    # #180①/G16(2026-12-03): 103 个 html 共 ~196MB, 一轮被看门狗 kill 后 marker 残留会让
    # 下一轮无条件全量 204.8MB(循环风险)。开 resume_on_stale_marker + 分片 checkpoint:
    # 有可用进度(指纹仍一致)就按进度续传, 无进度/进度损坏才全量(fail-closed 不削弱);
    # 周日仍强制全量(每周一次全量校验, 设计保留, 见引擎内 _sunday_no_resume)。
    _incremental_upload(
        ts_dir, ["trade_sim_*.html"], "trade_sim", ".r2_trade_sim_html_state.json", label="trade-sim",
        checkpoint_every=5,
        resume_on_stale_marker=True,
        gzip_compress=_channel_gzip_enabled("trade-sim"),
        on_fail=_channel_on_fail(
            "trade-sim", "upload-trade-sim", "trade_sim",
            "(trade_sim/*.html 为首页模拟回测详情页)"))


def cmd_upload_trade_sim_json():
    """上传 static-site/data/trade_sim/*.json 到 R2 trade_sim_data/ 前缀。

    R2 key = trade_sim_data/trade_sim_{id}_stats.json + trade_sim_{id}_full.json。
    前端 fetchJSON 实际走 Worker /r2/ 代理:
    https://ss.fx8.store/r2/trade_sim_data/trade_sim_{id}_stats.json (app.js:31325/31331/32779)。
    用 trade_sim_data/ 前缀避开现有 trade_sim/ HTML 前缀冲突。
    2026-12-03 G15 实测: 预压缩 gzip 对象经该路径 br/gzip/identity 三形态取回均逐字节 == 源 JSON
    (Worker 方案B 解压后按客户端编码重新压缩, 无双重编码)。
    export.py 生成 100 品种 × (stats+full) × (.json) = 400 文件 ~275M。
    deploy.sh 调本命令同步 R2（2026-07-22 迁出 git，解决 s.sugas.site 300MB 超限 404）。

    simulate_trade.py 按 __file__ 写 ROOT(trade/)static-site/data/trade_sim/（非 REPO）,
    REPO=trade-data 时 trade-data/static-site/data/trade_sim/ 不存在,回退 ROOT(trade/)。
    （2026-07-25 AZ28 根治:此前 deploy.sh 从 trade-data 跑时本命令 sys.exit 无文件）
    #212(2026-10-07): 失败 loud 化(on_fail → _notify_channel_upload_fail, 见 _channel_on_fail);
    此前该通道失败只被 deploy 链「全池抽 20 文件」概率性兜底, 用户侧静默。
    """
    ts_dir = STATIC_DIR / "data/trade_sim"
    if not ts_dir.exists() or not any(ts_dir.glob("*.json")):
        ts_dir = ROOT / "static-site" / "data" / "trade_sim"
    if not any(f.exists() for f in ts_dir.glob("*.json")):
        sys.exit(f"无 trade_sim json: {ts_dir}")
    # 失败时引擎内部已 print FAILED_FILES + exit 1
    # #180①/G16(2026-12-03): 同 trade-sim html 通道, 507 个 json 共 ~378MB, marker 残留
    # 会整轮全量。开 resume_on_stale_marker + checkpoint(每 5 个落一次进度, 被打断最多重传
    # 4 个文件); 周日仍强制全量(每周一次全量校验, 设计保留)。
    _, _, _, uploaded_keys = _incremental_upload(
        ts_dir, ["*.json"], "trade_sim_data", ".r2_trade_sim_json_state.json", label="trade-sim-json",
        checkpoint_every=5,
        resume_on_stale_marker=True,
        gzip_compress=_channel_gzip_enabled("trade-sim-json"),
        on_fail=_channel_on_fail(
            "trade-sim-json", "upload-trade-sim-json", "trade_sim_data",
            "(trade_sim/*.json 为首页模拟回测弹窗走势/统计卡数据源)"))
    # 清 CF 边缘缓存(同其他 R2 前缀命令模式):uploaded_keys 含 "trade_sim_data/" 前缀,
    # cache_prefix="/r2/" -> "/r2/trade_sim_data/{id}_stats.json" 匹配 r2ProxyHandler cacheKey。
    # 2026-08-19 补:此前本命令从不 purge, trade_sim JSON 在 CF edge 残留最长 4h,
    # 19:00 重跑后被旧快照遮挡新费率数据(cmd_purge_low_freq 也只扫 data/ 顶层不递归此子目录)。
    purge_cache(uploaded_keys, cache_prefix="/r2/")


def cmd_upload_index():
    """上传 static-site/data/index/*.json 到 R2 index/ 前缀。

    R2 key = index/{id}-all.json。
    前端改 fetchJSON -> https://ssd.fx8.store/index/{id}-all.json。
    intraday_snapshot 盘中会重写本地 index/{iid}-all.json，deploy.sh 调本命令同步 R2。
    #212(2026-10-07): 失败 loud 化(on_fail → _notify_channel_upload_fail, 见 _channel_on_fail);
    此前该通道失败只被 deploy 链「全池抽 20 文件」概率性兜底, 用户侧静默。
    """
    idx_dir = STATIC_DIR / "data/index"
    if not any(f.exists() for f in idx_dir.glob("*.json")):
        sys.exit(f"无 index json: {idx_dir}")
    # 失败时引擎内部已 print FAILED_FILES(rel 相对 index/, intraday_snapshot.sh 抓取引用告警 body)+ exit 1
    _, _, _, uploaded_keys = _incremental_upload(
        idx_dir, ["*.json"], "index", ".r2_index_state.json", label="index",
        on_fail=_channel_on_fail(
            "index", "upload-index", "index",
            "(index/*-all.json 为首页指数K线/情绪曲线叠图数据源)"))
    # 清 CF 边缘缓存(同 cmd_upload_industry 模式):uploaded_keys 含 "index/" 前缀,
    # cache_prefix="/r2/" -> "/r2/index/{id}-all.json" 匹配 r2ProxyHandler cacheKey。
    # 不用 "/r2/index/" 否则双 index 致 purge 无效。
    purge_cache(uploaded_keys, cache_prefix="/r2/")


def cmd_upload_etf_hist():
    """上传 static-site/data/etf/*.json 到 R2 etf/ 前缀(#10 ETF 弹窗长历史, 2026-08-22)。

    R2 key = etf/{code}-all.json(1532 只全史日K, scripts/export_etf_hist.py 生成)。
    前端 ETF 评分弹窗 period tab 懒加载 fetchJSON -> https://ss.fx8.store/r2/etf/{code}-all.json。

    2026-09-15 迁移进通用增量引擎 _incremental_upload(口径零变化):
      - C 档指纹 _etf_hist_md5 = 剔除 exported_at 后规范化序列化 md5(前端零消费, 已 grep 核实),
        数据本体(ohlc/name/count/date 等)真变才传, 免疫 export 每天全量重写 mtime 抖动;
      - 沿用状态文件名 .r2_etf_hist_state.json(旧单字段 {name:md5} 格式引擎 _norm_state_val
        兼容读取); 首跑/状态损坏退化全量、周日强制全量、原子写状态、宁多传不漏传语义不变;
      - 新增层2 ETag 对账(本次 PUT 后 HEAD 对 ETag==本地 md5, 不一致判失败)。
    purge 只清本次实际上传 key(cache_prefix="/r2/")。
    #212(2026-10-07): 失败 loud 化(on_fail → _notify_channel_upload_fail, 见 _channel_on_fail);
    此前回填链(echo-only)+ deploy 链抽样双静默面, 用户侧静默。
    """
    etf_dir = STATIC_DIR / "data/etf"
    if not any(f.exists() for f in etf_dir.glob("*.json")):
        sys.exit(f"无 etf json: {etf_dir} (先跑 scripts/export_etf_hist.py 生成)")
    _, _, _, uploaded_keys = _incremental_upload(
        etf_dir, ["*.json"], "etf", ".r2_etf_hist_state.json",
        fingerprint=_etf_hist_md5, label="etf-hist",
        on_fail=_channel_on_fail(
            "etf-hist", "upload-etf-hist", "etf",
            "(etf/{code}-all.json 为 ETF/标的弹窗长历史K线数据源)"))
    purge_cache(uploaded_keys, cache_prefix="/r2/")


def _fund_nav_failed_list_path() -> Path:
    """fund-nav 上次失败桶清单(由 fund_nav_upload_async.sh 落盘; 2026-11-30 批次2)。

    优先读 `FUND_NAV_FAILED_LIST_PATH`(异步脚本显式传入 = 与它写盘同一路径, 防
    REPO 未 export 时 STATIC_DIR 根与 shell 的 $REPO 不是同一棵树); 缺省按数据根推导。
    """
    override = os.environ.get("FUND_NAV_FAILED_LIST_PATH")
    if override:
        return Path(override)
    return STATIC_DIR.parent / "data" / "alerts" / "fund_nav_upload_failed.json"


def _load_fund_nav_priority():
    """读上次失败桶清单 → 待优先补传的桶文件名列表; 缺失/损坏一律返回 [](fail-open)。"""
    p = _fund_nav_failed_list_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, list):
        return []
    return [str(f) for f in files if isinstance(f, str) and f and "/" not in f and "\\" not in f]


def _clear_fund_nav_failed_list() -> None:
    """上传全成功后清除失败清单(只有本函数调用方 = 全成功返回路径)。"""
    try:
        _fund_nav_failed_list_path().unlink(missing_ok=True)
    except OSError as e:  # noqa: BLE001
        print(f"[fund-nav] ⚠ 失败清单清理失败(下次仍是优先清单, 无害): {e}", file=sys.stderr)


def cmd_upload_fund_nav():
    """上传 static-site/data/nav_bucket/*.json 到 R2 nav_bucket/ 前缀(#11 基金弹窗净值走势, 2026-08-25)。

    R2 key = nav_bucket/{xx}.json(256 桶全史净值, scripts/export_fund_nav.py 生成)。
    前端基金评分弹窗「净值走势」period tab 懒加载 fetchJSON ->
    https://ss.fx8.store/r2/nav_bucket/{xx}.json 取桶内 map[code](复刻 etf/{code}-all.json
    模式: worker /r2/ 为通用 key 代理无前缀白名单, 新前缀零 worker 改动)。
    implementer skill §3.1 按前缀建独立命令; nav_bucket/ 子目录不被 upload-data-large/upload-all-data 的
    非递归 *.json glob 覆盖, 无双副本风险。已接入 update_all.sh / deploy.sh。

    **2026-09-23 桶化**(docs/ops/task-slow-rootcause-20260923.md §9B): 原 per-code 26458
    个文件(9-22 传 21957 个 6225s 占 deploy 56%) -> 桶化后 PUT 次数固定 256, 上传耗时
    有界。桶名 = FNV-1a hash(code) 末 8bit(00-ff), 前后端同构(_fund_bucket ==
    app.js _fundNavBucket, 防第二份实现漂移 §5.4⑦)。

    2026-09-15 迁移进通用增量引擎 _incremental_upload(口径零变化):
      - A 档整文件字节 md5。export_fund_nav.py **不放 exported_at 字段**(与 etf-hist 差异),
        桶内容只在净值序列真变化时变化; 清盘老基金序列冻结 -> 内容不变 -> 指纹不变 ->
        自然跳过, 每日真重传仅活跃桶;
      - 沿用状态文件名 .r2_fund_nav_state.json(旧单字段 {name:md5} 引擎 _norm_state_val 兼容)
        + checkpoint_every=500 断点续传(治「超时 kill→状态缺失→下次更慢全量→再被 kill」
        恶性循环), checkpoint 文件 .r2_fund_nav_ckpt.json 同名同仓;
      - 首跑/状态损坏退化全量、周日强制全量、原子写状态、宁多传不漏传语义不变;
      - 新增层2 ETag 对账(本次 PUT 后 HEAD 对 ETag==本地 md5, 不一致判失败)。
      - **跳过 purge(F3 主控拍板 NO_CACHE, 2026-08-25)**: worker 对 nav_bucket/ 前缀 no-store
        不查不写 edge cache, 前端每次回源 R2 拿最新; 日增量 256 keys 的 purge 本身秒级,
        但沿用 no-store 语义省掉(与旧 fund_nav/ 前缀一致)。
      - **部分成功前进状态(2026-11-30 P3-3)**: partial_state_advance=True。11-27 21:35 实测
        243 待传/3 个瞬时失败(backup readback / write unconfirmed)⇒ 旧口径整轮不写 state,
        state 停留 18:52(243/256 md5 与 R2 不一致), 次日起每天把 240 个已确认桶重传一遍。
        现改为「已 ETag 确认项先入账、失败项留待下轮」; 配合 recover-protected 恢复后回写
        state(_sync_nav_state_from_recovered), 账目与 R2 逐位对齐且不牺牲「宁多传不漏传」。
    """
    nav_dir = STATIC_DIR / "data/nav_bucket"
    if not any(f.exists() for f in nav_dir.glob("*.json")):
        sys.exit(f"无 nav_bucket json: {nav_dir} (先跑 scripts/export_fund_nav.py 生成)")
    # 2026-11-30 批次2: 上次失败桶优先补传(清单由异步脚本失败轮落盘; 读不到=空清单零行为变化)。
    # 只有全成功才会从 _incremental_upload 正常返回 → 返回后清清单; 失败走引擎内 sys.exit(1),
    # 清单保留给下一轮(异步脚本失败轮会刷新内容)。宁多传不漏传语义不变。
    priority = _load_fund_nav_priority()
    if priority:
        print(f"[fund-nav] 读取上次失败桶清单 {len(priority)} 个, 本轮优先补传: "
              f"{', '.join(priority[:10])}{' …' if len(priority) > 10 else ''}")
    # 2026-11-30 批次2 返修(P1-1): 并轮重试由 fund-nav 异步脚本传 `FUND_NAV_RETRY_ONLY_FILES`
    # (首轮最后一条 FAILED_FILES) ⇒ 引擎只传这些桶(protected 语义保留, 逐桶仍走覆盖前备份);
    # 不再依赖 checkpoint——nav_bucket 全为受保护对象, resumed_rels 会整体排除 checkpoint。
    _only_raw = os.environ.get("FUND_NAV_RETRY_ONLY_FILES") or ""
    only_rels = {s.strip() for s in _only_raw.split(",") if s.strip()} or None
    if only_rels:
        print(f"[fund-nav] 失败桶定向重传: {len(only_rels)} 个({', '.join(sorted(only_rels)[:10])}"
              f"{' …' if len(only_rels) > 10 else ''})")
    # 失败时引擎内部已 print FAILED_FILES + exit 1(宁多传不漏传, checkpoint 续传语义在引擎内)
    _incremental_upload(
        nav_dir, ["*.json"], "nav_bucket", ".r2_fund_nav_state.json",
checkpoint_every=500, label="fund-nav", partial_state_advance=True,
        priority_rels=priority, only_rels=only_rels)
    _clear_fund_nav_failed_list()
    # 不调 purge_cache(F3): 见 docstring。
    # 2026-12-07 R2 压容量(用户拍板): nav 发布成功收尾后自动清 protected-versions nav_bucket
    # 旧版快照(apply=True, 窗口 1 天, 见 _prune_protected_nav_versions)。异常只打
    # R2_PROTECTED_PRUNE 警告到 stderr **不改 nav 发布 rc**(主发布已完成; 清理失败下一轮
    # nav 发布自动重试); env R2_PROTECTED_PRUNE_DISABLE=1 可关。
    if (os.environ.get("R2_PROTECTED_PRUNE_DISABLE") or "").strip() == "1":
        print("[fund-nav] R2_PROTECTED_PRUNE_DISABLE=1, 跳过 protected-versions nav 旧版清理")
    else:
        try:
            _prune_protected_nav_versions(apply=True)
        except Exception as e:  # noqa: BLE001 — 自动清理绝不能拖垮 nav 发布退出码
            print("R2_PROTECTED_PRUNE: " + json.dumps({
                "error": f"{type(e).__name__}: {e}"[:400],
                "action": "prune-failed-nav-publish-unaffected"}, ensure_ascii=False),
                file=sys.stderr, flush=True)


def cmd_upload_accum_nav():
    """上传 static-site/data/accum_nav/*.json 到 R2 accum_nav/ 前缀(凯利 G/H/I 强平日真实净值 per-ETF 懒加载, 2026-09-17)。

    R2 key = accum_nav/{code}.json(~1554 只全史累计净值, export_accum_nav_map.py --all 生成拆分)。
    前端 common.js _kkellyRealNavEnsureCodes 懒加载 fetchJSON ->
    https://ss.fx8.store/r2/accum_nav/{code}.json(仅拉组合涉及的 ≤116 只, 复刻 etf/{code}-all.json
    模式: worker /r2/ 为通用 key 代理无前缀白名单, 新前缀零 worker 改动)。
    全量 accum_nav_map.json 继续每日生成+上传(data-large), 作回测本地源 + 对账对象 + 回退兜底(§23.7 新增不改旧)。

    2026-09-17 复用通用增量引擎 _incremental_upload(与 fund-nav 同口径):
      - A 档整文件 md5。accum_nav/{code}.json **不放 exported_at 字段**, 且历史日 nav append-only 永不变,
        文件内容只在「该 ETF 新增净值日」时变化 → 每日增量仅更新昨日新出的 code 子集;
      - 状态文件名 .r2_accum_nav_state.json; 首跑/状态损坏退化全量、周日强制全量、原子写状态、
        宁多传不漏传语义不变(与 fund-nav 同, 对象数仅 ~1554 无 checkpoint 需求);
      - 层2 ETag 对账(本次 PUT 后 HEAD 对 ETag==本地 md5, 不一致判失败)。
      - purge 用 etf 模式(非 fund_nav no-store): 边缘 3600s + 上传后 purge 本次 key(cache_prefix="/r2/"),
        nav 历史日 append-only 强平日都是历史日期, 1h 边缘缓存重开弹窗零流量(方案 §三 依据)。
    #212(2026-10-07): 失败 loud 化(on_fail → _notify_channel_upload_fail, 见 _channel_on_fail);
    此前该通道无任何 deterministic 告警, 用户侧静默。
    """
    nav_dir = STATIC_DIR / "data/accum_nav"
    if not any(f.exists() for f in nav_dir.glob("*.json")):
        sys.exit(f"无 accum_nav json: {nav_dir} (先跑 scripts/export_accum_nav_map.py --all 生成)")
    _, _, _, uploaded_keys = _incremental_upload(
        nav_dir, ["*.json"], "accum_nav", ".r2_accum_nav_state.json",
        label="accum-nav",
        on_fail=_channel_on_fail(
            "accum-nav", "upload-accum-nav", "accum_nav",
            "(accum_nav/{code}.json 为全站净值走势(凯利 G/H/I 真实净值)数据源)"))
    purge_cache(uploaded_keys, cache_prefix="/r2/")


def cmd_upload_industry():
    """上传 static-site/data/industry-* 到 R2 industry/ 前缀（保留原相对路径）。

    覆盖：
      - industry-{all,5y,3y}-indices/{iid}.json + {iid}-detail.json
      - industry-{all,5y,3y}-meta.json + -concepts.json
      - industry-{1y,3m,6m,1m}.json（非拆分 range 单文件）
    R2 key = industry/{原 data/ 下相对路径}，如 industry/industry-all-indices/{iid}.json。
    前端改 fetchJSON ./data/industry-X -> https://ssd.fx8.store/industry/industry-X。
    intraday_snapshot 盘中会重算 write_industry_split 重写本地文件，deploy.sh 调本命令同步 R2。

    2026-09-15 迁增量引擎(A 档整文件 md5, 4 组 glob pattern 保留): 非交易日全省, 盘中/盘后
    行情天天变时只传变化文件。
    #212(2026-10-07): 失败 loud 化(on_fail → _notify_channel_upload_fail, 见 _channel_on_fail);
    此前该通道无任何 deterministic 告警, 用户侧静默。
    """
    data_dir = STATIC_DIR / "data"
    # 3 个拆分目录 + 扁平 industry-*.json
    patterns = [
        "industry-all-indices/*",
        "industry-5y-indices/*",
        "industry-3y-indices/*",
        "industry-*.json",
    ]
    if not any(f.exists() for pat in patterns for f in data_dir.glob(pat)):
        sys.exit(f"无 industry 文件: {data_dir}/industry-*")
    _, _, _, uploaded_keys = _incremental_upload(
        data_dir, patterns, "industry", ".r2_industry_state.json", label="industry",
        on_fail=_channel_on_fail(
            "industry", "upload-industry", "industry",
            "(industry/* 为首页行业卡/行业详情数据源)"))
    purge_cache(uploaded_keys, cache_prefix="/r2/")


def cmd_upload_public_fund():
    """上传 static-site/data/public_fund*.json 到 R2 public_fund/ 前缀(按类别,无大小阈值)。

    覆盖当前 5 小样本 + 未来全量品种(public_fund-{id}-holdings-5y.json 等)。
    架构同 lab/index/industry(按路径前缀,非大小阈值),新增品种自动走 R2 零维护。
    2026-09-15 迁增量引擎(A 档整文件 md5); 无文件=正常(引擎返回 0 待传, 不 purge)。
    #212(2026-10-07): 失败 loud 化(on_fail → _notify_channel_upload_fail, 见 _channel_on_fail);
    此前该通道无任何 deterministic 告警, 用户侧静默。
    """
    data_dir = STATIC_DIR / "data"
    _, _, _, uploaded_keys = _incremental_upload(
        data_dir, ["public_fund*.json"], "public_fund",
        ".r2_public_fund_state.json", label="public-fund",
        on_fail=_channel_on_fail(
            "public-fund", "upload-public-fund", "public_fund",
            "(public_fund_* 为公募筛选器/持仓分布数据源)"))
    purge_cache(uploaded_keys, cache_prefix="/r2/")


# ---- 通道级告警「可延后」契约(2026-12-04, R2 通道告警降噪试点) ----
# 背景: 包装层 r2_upload_async.sh 收尾已有「先 verify-channels 轻量对账、真缺口才告警」的降噪,
#   但本文件的通道级 notify 在**对账之前**就发了 critical(12-03 all-data 22/33 案例: 同轮日志
#   明确写「轻量对账通过, 疑似看门狗超时噪音, 不告警」, 用户仍收到通道级 critical)。
# 契约(只给包装层用, 独立运行默认不变):
#   R2_DEFER_CHANNEL_ALERT=1 且 R2_CHANNEL_FAIL_RECORD=<path>  ⇒ 通道失败只**追加一行 JSON**到记录
#   文件(任务/通道/前缀/计数/失败文件清单), 不发 critical; 由包装层在对账后统一判定:
#     对账通过 → 结构化日志(不发告警); 对账失败 → 一条聚合 critical(含任务/通道/数字/对账结果)。
#   记录写失败 ⇒ 回退即时 critical(绝不静默)。
#   未设开关(独立 `python scripts/upload_r2.py upload-xxx`) ⇒ 逐字保持改动前的 severe 即时告警。
_R2_DEFER_CHANNEL_ALERT_ENV = "R2_DEFER_CHANNEL_ALERT"
_R2_CHANNEL_FAIL_RECORD_ENV = "R2_CHANNEL_FAIL_RECORD"
# 包装层 R2_FAIL 里的 desc → 本文件通道 label(仅 upload-feed 名字不同: 它调 upload-data-files)。
_R2_DESC_TO_CHANNEL = {"upload-feed": "data-files"}


def _channel_fail_defer_enabled():
    return (os.environ.get(_R2_DEFER_CHANNEL_ALERT_ENV) or "").strip() == "1"


def _record_channel_fail(label, cmd_name, r2_prefix, ok, total, failed_rels, impact_note):
    """把一次通道失败追加到延后记录文件(JSONL)。返回 True=已记录(调用方应跳过即时告警)。

    只做「数据落到文件」, 不做任何判定 —— 判定/聚合在包装层 r2_upload_async.sh finalize_verify(),
    避免把 wrapper 逻辑塞进上传器(2026-12-04 任务书约束)。
    """
    path = (os.environ.get(_R2_CHANNEL_FAIL_RECORD_ENV) or "").strip()
    if not path:
        return False
    rec = {
        "ts": datetime.datetime.now().isoformat(timespec="seconds"),
        "channel": label,
        "cmd": cmd_name,
        "prefix": r2_prefix,
        "ok": ok,
        "total": total,
        "failed": len(failed_rels or []),
        "files": sorted(str(r) for r in failed_rels or []),
        "impact": impact_note,
    }
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return True
    except Exception as _e:
        print(f"⚠ R2 通道失败记录写入失败(回退即时告警, 不静默): {_e}", file=sys.stderr)
        return False


def _notify_channel_upload_fail(label, cmd_name, r2_prefix, ok, total, failed_rels,
                                impact_note="(fund_score 为场外基金评分 fallback 数据源)"):
    """R2 通道上传失败 loud 告警(#193, 2026-10-05, §18 L48 同族静默根治第一批)。

    背景: fund_score 链每日活跃(update_all.sh + pf_score_daily/weekly 三方调用), 其上传走
    _upload_glob(非增量引擎), 失败只由调用方 echo / 记 rc ⇒ 用户侧静默(fund_score 也不在 deploy
    的 R2_FAIL 框架里, 无 verify-channels 兜底)。此处在上传命令**单点**发声(复用既有 notify.py,
    不新造轮子), 一处覆盖全部调用方(根因单点修, 非逐 caller 打补丁)。
    判据锚在**退出码 ok!=total**(稳定标识), 不 grep 日志文本/字段值(memory
    data-source-switch-field-filter-blindspot)。
    impact_note(可选, #204 2026-10-06): 「含义」行末尾对该 R2 前缀影响的括注。默认值 = #193
    两个既有调用点(fund-score/offshore-fund)的历史文案, 逐字保持字节不变; 新接入通道(etf-score)
    传入本通道自己的括注(名称/作用域不同), 避免把 fund_score 的影响说明误挂到别的通道。
    ⚠️ 自测涉及本路径必须先打桩 notify(§18 L48 / memory notify-script-selftest-must-stub):
    test_193_r2_channel_coverage.py 已 monkeypatch notify.send/check_dedup/update_dedup,
    并先证打桩生效(未产生真实外发)。
    2026-12-04: 入口先过「可延后」契约(见 _R2_DEFER_CHANNEL_ALERT_ENV): 包装层传开关时只落记录
    不发 critical; 记录不可写则**落回下面的即时告警**(防延后机制变成静默黑洞)。
    """
    if _channel_fail_defer_enabled():
        if _record_channel_fail(label, cmd_name, r2_prefix, ok, total, failed_rels, impact_note):
            print(f"R2_CHANNEL_FAIL_DEFERRED: channel={label} cmd={cmd_name} prefix={r2_prefix} "
                  f"ok={ok} total={total} failed={len(failed_rels or [])} "
                  f"files={_fmt_name_list(sorted(str(r) for r in failed_rels or []))} "
                  f"notice=已延后, 由包装层对账后统一判定(本次不发 critical)", file=sys.stderr)
            return
    names = _fmt_name_list(sorted(str(r) for r in failed_rels)) if failed_rels else "无明细"
    try:
        sys.path.insert(0, str(ROOT / "scripts"))
        import notify  # noqa: E402
        _dk = f"r2_channel_upload_fail_{label}"
        if not notify.check_dedup(_dk, 21600):
            notify.send(
                f"[告警] R2 上传失败: {label} 通道({ok}/{total})",
                f"upload_r2.py {label} 通道(R2 前缀 {r2_prefix}/)上传 {ok}/{total} 个文件成功后失败。\n"
                f"失败文件: {names}\n"
                f"含义: 前端读该 R2 前缀的展示位会停在旧版/缺文件{impact_note}。\n"
                f"处置: 查网络/凭证后手动补传: bash scripts/upload_r2.py {cmd_name}",
                severe=True, from_prefix="[告警]",
            )
            notify.update_dedup(_dk)
    except Exception as _e:
        print(f"⚠ notify 告警发送失败(不阻塞): {_e}", file=sys.stderr)


def _channel_on_fail(label, cmd_name, r2_prefix, impact_note):
    """#212(2026-10-07): 造 `_incremental_upload` 用的 on_fail 回调 `(ok, total, failed_rels) -> None`。

    A 类增量通道(本批 13 条)共用同一发声点(§5.1 消除重复, 不逐通道写 13 个雷同函数):
    引擎仅在 `ok != total` 的失败分支、`sys.exit(1)` 之前调用一次 → 复用
    `_notify_channel_upload_fail`(同 fund-score/offshore-fund/etf-score 的 severe 级 / 6h 去重 /
    文案骨架), 仅「含义」括注换成各通道自己的作用域说明(名称/作用域不同, 不误挂 fund_score 文案)。

    背景: 此前这些通道上传失败只被调用方 `echo` / deploy 链的「全池抽 20 文件」概率性兜底吞掉,
    用户侧静默(证据见 docs/ops/212-channel-failure-matrix-20261007.md, 17 行通道 × 失败后果表)。
    ⚠️ 仅 `ok != total` 触发 —— export-guard(L1374)/ `total == 0`(L1466-1467)/ cmd 级前置
    「无 xxx json」(如 lab L774)三类退出路径**触达不到 on_fail**, 不是失败挂点(挂了会误报)。
    ⚠️ 自测涉及本路径必须先打桩 notify(§18 L48 / memory notify-script-selftest-must-stub)。
    """
    def _cb(ok, total, failed_rels):
        _notify_channel_upload_fail(label, cmd_name, r2_prefix, ok, total, failed_rels,
                                    impact_note=impact_note)
    return _cb


def cmd_upload_offshore_fund():
    """上传 static-site/data/offshore_fund*.json 到 R2 offshore_fund/ 前缀。

    ⚠ 定时链已停用(2026-08-22 P2-15, 用户确认): update_all.sh/deploy.sh 不再调用, 仅手动使用(#84 未来用 export_offshore_fund.py 生成后手动上传)。
    筛选器阶段0(2026-08-02 新增): 7 类 JSON(5 大文件 >1MB + 2 小文件, 全量后均大)。
    按类别走 R2(implementer skill §3.1 新类别按前缀建独立命令, 不依赖 1MB 阈值兜底)。
    offshore_fund_basic 13MB / performance 5.8MB / manager 6.7MB / purchase_status 4.9MB / rating 2.4MB。
    #193(2026-10-05): 失败 loud 化(单点 notify, 见 _notify_channel_upload_fail)。
    """
    data_dir = STATIC_DIR / "data"
    ok, total, failed_rels, uploaded_keys = _upload_glob(data_dir, ["offshore_fund*.json"], "offshore_fund")
    if total == 0:
        print(f"⚠ 无 offshore_fund json: {data_dir}/offshore_fund*.json")
        return
    if ok != total:
        _notify_channel_upload_fail("offshore-fund", "upload-offshore-fund",
                                    "offshore_fund", ok, total, failed_rels)
        sys.exit(1)
    purge_cache(uploaded_keys, cache_prefix="/r2/")


def cmd_upload_fund_score():
    """上传 static-site/data/fund_score*.json 到 R2 规范前缀 fund_score/ + 兜底前缀 data/。

    阶段1 评分引擎(2026-07-20 新增): fund_score.json(头部2000) + fund_score_top.json(Top100)。
    按类别走 R2(implementer skill §3.1 新类别按前缀建独立命令, 不依赖 1MB 阈值兜底)。
    前端 app.js 以 https://ss.fx8.store/r2/fund_score/fund_score_top.json 作场外基金评分
    fallback 数据源(API 失败/未就绪保底不白屏) ⇒ 该前缀 R2 缺/旧 = 用户可见。
    #193(2026-10-05): 失败 loud 化(单点 notify, 见 _notify_channel_upload_fail); 此前仅被
    update_all.sh 的 echo 吞掉(不在 deploy R2_FAIL 框架)。
    #438(2026-12-25, docs/ops/cf-fallback-staleness-20261225.md 方案 A): 双写 data/ 前缀。
    根因: /data/fund_score*.json 自 2026-08-29 一次性上传后**零写入通道**
    (_DATA_EXCLUDE_PREFIXES 排除 fund_score, 防 data-large/all-data 双副本), 而 worker 给它配
    600s 日更 TTL、前端 fetchJSON 第三级兜底指向它 ⇒ 兜底一旦被触发就返回 8-28 旧 Top100 假成功。
    本命令是 fund_score 的唯一写者: 规范前缀写成功后, 同一批本地文件原样再写到 data/ 前缀
    (内容逐字节相同), 恢复「worker TTL/前端兜底 = 活文件」的设计契约。
    两前缀各自 purge: 规范前缀 /r2/fund_score/*(r2ProxyHandler), data/ 前缀 /data/*(dataRewriteHandler)。
    data/ 双写失败同样走本通道 loud(单点 _notify_channel_upload_fail), 不静默。
    """
    data_dir = STATIC_DIR / "data"
    ok, total, failed_rels, uploaded_keys = _upload_glob(data_dir, ["fund_score*.json"], "fund_score")
    if total == 0:
        print(f"⚠ 无 fund_score json: {data_dir}/fund_score*.json")
        return
    if ok != total:
        _notify_channel_upload_fail("fund-score", "upload-fund-score",
                                    "fund_score", ok, total, failed_rels)
        sys.exit(1)
    purge_cache(uploaded_keys, cache_prefix="/r2/")

    # #438 双写兜底前缀 data/(单写者: data-large/all-data 仍排除 fund_score*, 防抢写)
    ok_d, total_d, failed_d, uploaded_keys_d = _upload_glob(data_dir, ["fund_score*.json"], "data")
    if total_d == 0:
        # 规范前缀刚上传成功却此处零文件 = 文件在两次 glob 间消失(结构异常), 必须 loud 不静默
        _notify_channel_upload_fail(
            "fund-score-data", "upload-fund-score", "data", 0, 0, [],
            impact_note="(data/fund_score* 为前端第三级兜底数据源)")
        sys.exit(1)
    if ok_d != total_d:
        _notify_channel_upload_fail(
            "fund-score-data", "upload-fund-score", "data", ok_d, total_d, failed_d,
            impact_note="(data/fund_score* 为前端第三级兜底数据源)")
        sys.exit(1)
    purge_cache(uploaded_keys_d, cache_prefix="/")


def _etf_score_on_fail(ok, total, failed_rels):
    """#204(2026-10-06): etf-score 通道增量上传失败 → loud 告警(引擎 on_fail 回调)。

    本通道走 _incremental_upload(引擎自身在 ok!=total 时 sys.exit(1), 调用方拿不到返回值),
    故经引擎 on_fail 回调单点发声, 复用 _notify_channel_upload_fail(同 fund-score/offshore-fund
    的严重级别/6h 去重/文案骨架); 仅「含义」括注换成本通道自己的作用域说明。
    """
    _notify_channel_upload_fail(
        "etf-score", "upload-etf-score", "data", ok, total, failed_rels,
        impact_note="(etf_score_list_* 为 ETF 评分三大榜(buy/sell/hold)前端数据源)")


def cmd_upload_etf_score():
    """上传 static-site/data/etf_score_list_*.json 到 R2 data/ 前缀。

    P0-2 (2026-08-05): 原 18MB 单文件 etf_score_list.json 拆 3 JSON (buy/sell/hold),
    前端懒加载 hold (初始只加载 buy+sell ~153KB br, hold 783KB br 点"持有观察"才加载)。
    3 文件均走 R2 data/ 前缀(前端硬编码 ssd.fx8.store/data/ URL), 不依赖 upload-data-large 阈值。
    implementer skill §3.1 新类别按前缀建独立命令; upload-data-large exclude etf_score_list_ 防双副本。
    etf_score_list_buy.json ~1.4MB / sell ~1.2MB / hold ~13MB, 均 >1MB 但走独立命令非阈值兜底。
    2026-09-15 迁增量引擎(A 档整文件 md5): 盘后重算时天天变, 非交易日全省。
    #204(2026-10-06): 失败 loud 化(单点 notify, 见 _notify_channel_upload_fail / _etf_score_on_fail);
    此前仅被 update_all.sh:206 的「|| echo」吞掉(该调用点不在其聚合告警框架), 用户侧静默。
    """
    data_dir = STATIC_DIR / "data"
    _, _, _, uploaded_keys = _incremental_upload(
        data_dir, ["etf_score_list_*.json"], "data",
        ".r2_etf_score_state.json", label="etf-score", on_fail=_etf_score_on_fail)
    purge_cache(uploaded_keys, cache_prefix="/r2/")


def cmd_upload_kelly_parts():
    """上传 static-site/data/signal_kelly_trades_parts/*.json 到 R2 data/signal_kelly_trades_parts/ 前缀。

    2026-08-22 首页模拟回测弹窗分片加载(recent.json 热区片 + t{YYYY}.json 年片)。
    implementer skill §3.1 新类别按前缀建独立命令(子目录不被 upload-data-large/upload-all-data 的非递归
    *.json glob 覆盖, 必须独立命令)。前端走 /data/ rewrite 原生 URL, R2 key =
    data/signal_kelly_trades_parts/<name>, purge 用默认 cache_prefix="/"(匹配 dataRewriteHandler)。
    2026-09-15 迁增量引擎(B 档结构化指纹: 剔除 generated_at/period_cutoffs/buy_amount 后
    md5, 前端零消费已 grep 核实) —— 深历史片(t2019/t2016 等)跨天本体一致可省, 工作日
    省 ~10-15MB, 非交易日全省。
    #212(2026-10-07): 失败 loud 化(on_fail → _notify_channel_upload_fail, 见 _channel_on_fail);
    此前该通道无任何 deterministic 告警, 用户侧静默。
    """
    parts_dir = STATIC_DIR / "data" / "signal_kelly_trades_parts"
    _, _, _, uploaded_keys = _incremental_upload(
        parts_dir, ["*.json"], "data/signal_kelly_trades_parts",
        ".r2_kelly_parts_state.json", fingerprint=_kelly_parts_md5, label="kelly-parts",
        gzip_compress=_channel_gzip_enabled("kelly-parts"),
        on_fail=_channel_on_fail(
            "kelly-parts", "upload-kelly-parts", "data/signal_kelly_trades_parts",
            "(signal_kelly_trades_parts/* 为首页模拟回测弹窗凯利分片数据源)"))
    purge_cache(uploaded_keys)


def cmd_upload_kelly_parts_sdc():
    """上传 static-site/data/signal_kelly_trades_sdc_parts/*.json 到 R2 data/signal_kelly_trades_sdc_parts/ 前缀。

    #91(2026-09-06) 当日收盘对比档分片: 凯利回测页「买入口径」切到「当日收盘」时按年分片渐进加载,
    产物与 NDO(次日开盘)完全独立(signal_kelly_trades_sdc_parts/), 由 signal_kelly_backtest.py
    KELLY_BUY_NEXTDAY=0 生成。implementer skill §3.1 同规矩独立命令(子目录 glob 不递归); 前端 /data/ rewrite
    R2 key = data/signal_kelly_trades_sdc_parts/<name>, purge 默认 cache_prefix="/"。
    2026-09-15 迁增量引擎(B 档结构化指纹, 同 kelly-parts)。
    #212(2026-10-07): 失败 loud 化(on_fail → _notify_channel_upload_fail, 见 _channel_on_fail);
    此前该通道无任何 deterministic 告警, 用户侧静默(非默认口径但用户可切)。
    """
    parts_dir = STATIC_DIR / "data" / "signal_kelly_trades_sdc_parts"
    _, _, _, uploaded_keys = _incremental_upload(
        parts_dir, ["*.json"], "data/signal_kelly_trades_sdc_parts",
        ".r2_kelly_sdc_state.json", fingerprint=_kelly_parts_md5, label="kelly-parts-sdc",
        gzip_compress=_channel_gzip_enabled("kelly-parts-sdc"),
        on_fail=_channel_on_fail(
            "kelly-parts-sdc", "upload-kelly-parts-sdc", "data/signal_kelly_trades_sdc_parts",
            "(signal_kelly_trades_sdc_parts/* 为模拟回测弹窗「当日收盘」口径分片数据源)"))
    purge_cache(uploaded_keys)


def cmd_upload_kelly_snapshots():
    """上传 static-site/data/signal_kelly_snapshots/*.json 到 R2 data/signal_kelly_snapshots/ 前缀。

    2026-09-04 信号凯利回测断链根治配套(每日快照+演进 index, 见 scripts/signal_kelly_snapshot.py)。
    implementer skill §3.1 新类别按前缀建独立命令(子目录不被 upload-data-large/upload-all-data 的非递归
    *.json glob 覆盖, 必须独立命令)。前端 lab 凯利区「演进」读 ./data/signal_kelly_snapshots/
    index.json(dataRewriteHandler 原生 URL), R2 key = data/signal_kelly_snapshots/<name>,
    purge 用默认 cache_prefix="/"(匹配 dataRewriteHandler)。
    2026-09-15 迁增量引擎(A 档整文件 md5): 每日新增快照=新文件自然增量, 旧快照不变跳过。
    #212(2026-10-07): 失败 loud 化(on_fail → _notify_channel_upload_fail, 见 _channel_on_fail);
    日链(s06)已响, deploy 链仅采样 => 补 deploy 路径静默面。
    """
    snap_dir = STATIC_DIR / "data" / "signal_kelly_snapshots"
    if not snap_dir.exists():
        print(f"ℹ 快照目录不存在(尚无快照): {snap_dir}")
        return
    _, _, _, uploaded_keys = _incremental_upload(
        snap_dir, ["*.json"], "data/signal_kelly_snapshots",
        ".r2_kelly_snapshots_state.json", label="kelly-snapshots",
        on_fail=_channel_on_fail(
            "kelly-snapshots", "upload-kelly-snapshots", "data/signal_kelly_snapshots",
            "(signal_kelly_snapshots/* 为 lab 凯利演进曲线 + 首页 K 档评级数据源)"))
    purge_cache(uploaded_keys)


# ---- data-large / all-data 文件集划分共享口径(2026-09-15 修双传, 设计文档 §1.1/§3.5) ----
# 两个命令都扫 static-site/data/ 顶层 *.json, 必须互斥(同 key 双传 = 纯浪费, 每天 ~34MB@4.2Mbps≈68s)。
# 口径: data-large 传「>=1MB 或 大 range 或 overfit_monitor 前缀」; all-data 传「其余小文件」。
# 互斥机检断言(data-large ∩ all-data = ∅)见 cmd_verify_r2 内部, 口径常量集中此处防两命令漂移。
# data-large / all-data 的排除前缀。⚠️ offshore_fund / fund_score 在此 = **设计, 非漏配**
# (#193 判定, 2026-10-05): 二者各有专属 upload 命令与独立 R2 前缀(offshore_fund/ · fund_score/,
# 见 cmd_upload_offshore_fund / cmd_upload_fund_score), data-large/all-data 传的是 data/ 前缀,
# 若不排除会与专属前缀形成**双副本上传**。其「对账覆盖」由 _R2_CHANNELS 里的同名通道承担
# (offshore-fund / fund-score), 与「是否进 data-large/all-data」是两回事, 别把排除误判为缺口。
# #438(2026-12-25): fund_score 现由 cmd_upload_fund_score **自己**双写 data/fund_score*.json
# (前端第三级兜底 + worker 600s TTL 的活文件契约), 故本排除必须**保持**——排除的是
# data-large/all-data 这条写者, 保证 data/ 前缀只有 cmd_upload_fund_score 一个写者, 防抢写。
_DATA_EXCLUDE_PREFIXES = ("industry-", "public_fund", "offshore_fund", "fund_score", "etf_score_list")
# 大 range 文件前端 dataUrl 必走 R2(与 app.js _R2_LARGE_RANGE_RE 同规则), 无大小限制上传
# (2026-08-03 sentiment-3y 962KB<1MB 漏传致线上 404 修复)
_LARGE_RANGE_RE = re.compile(r'-(?:all|5y|3y)\.json$')
LARGE_THRESHOLD = 1 * 1024 * 1024  # 1MB


def _is_data_large_file(f):
    """data-large 上传条件(满足任一): 大 range 文件(前端强制走 R2) / >=1MB 阈值兜底 /
    overfit_monitor 前缀(首页走势图盘后核心产物, static-site/data/ 已整体 gitignore 移出 git,
    不传 R2 则备站/主站 /data/ rewrite 拿不到; 2026-08-24 B拆分覆盖主文件+ext)。"""
    if any(f.name.startswith(p) for p in _DATA_EXCLUDE_PREFIXES):
        return False
    try:
        sz = f.stat().st_size
    except OSError:
        return False
    return (sz >= LARGE_THRESHOLD or bool(_LARGE_RANGE_RE.search(f.name))
            or f.name.startswith("overfit_monitor"))


def _is_all_data_excluded(f):
    """all-data 排除条件(True=跳过): 独立命令前缀 + simtrade.json + signal_kelly_trades
    + 大 range + overfit_monitor + >=1MB。后两者与 data-large 文件集互斥(修双传, 设计文档 §3.5)。"""
    name = f.name
    if any(name.startswith(p) for p in _DATA_EXCLUDE_PREFIXES):
        return True
    # simtrade.json 单一 owner = data-files(22:55 simtrade_export_publish.sh 上传)。2026-12-24
    # P0-5c F2: data-files 台账有 14 天 TTL,过期后本通道会重新接管 → 把「导出链可行性闸门
    # 挡下、R2 保留上一份可信 JSON」的语义破坏(用本地旧/被挡文件覆盖)。永久排除, 唯一写者=导出链。
    if name == "simtrade.json":
        return True
    if name.startswith("signal_kelly_trades"):
        return True
    if _LARGE_RANGE_RE.search(name):
        return True
    if name.startswith("overfit_monitor"):
        return True
    try:
        return f.stat().st_size >= LARGE_THRESHOLD
    except OSError:
        return False


def cmd_upload_data_large():
    """上传 static-site/data/ 顶层 >=1MB 或大 range(-all/-5y/-3y) 的 .json 到 R2 data/ 前缀。

    双源备份策略（2026-07-20 R2 优化根治 300MB）：
    - 前端暂未全改 R2 URL 的（a-stock/hk/global/sentiment/etf_national_team 大 range）：
      git 仍带（线上 ./data/ 读），R2 也有副本（前端改 URL 后可 .gitignore 移出 git）。
    - industry-* 已走 upload-industry（industry/ 前缀），此处排除避免重复。
    - public_fund* 已走 upload-public-fund（public_fund/ 前缀），此处排除避免重复。
    - index/industry-*-indices/lab/trade_sim 已各自独立命令，不在此上传。

    上传条件（满足任一）：
    1. 大 range 文件(all/5y/3y): 前端 dataUrl(_R2_LARGE_RANGE_RE) 强制走 R2,
       无大小限制上传(架构一致性; 2026-08-03 sentiment-3y 962KB<1MB 漏传致线上 404 修复)。
    2. >=1MB 的大文件: 阈值兜底,小文件留 git 减 R2 请求延迟。
    新增大文件自动覆盖（glob + 过滤，无需维护硬编码清单）。

    2026-09-15 迁增量引擎(A 档整文件 md5, 顺手改串行自写循环 → 8 线程): 稳定件
    (kelly_loss_features 等)跨天不变自然跳过, 工作日省稳定件, 非交易日全省。
    #212(2026-10-07): 失败 loud 化(on_fail → _notify_channel_upload_fail, 见 _channel_on_fail);
    此前 gold_night 链明确静默 + deploy 链抽样, 双静默面。
    """
    data_dir = STATIC_DIR / "data"
    # checkpoint_every=5(#360, 2026-10-30): 本通道常态只有 ~24 个文件、单文件大(全量 ~270MB),
    # 每 5 个落一次进度 ⇒ 一轮约 5 个落盘点, 被看门狗/超时打断最多重传 4 个文件;
    # 不能沿用 fund-nav 的 200(24 个文件永远落不了盘 = 等于没启用)。
    _, _, _, uploaded_keys = _incremental_upload(
        data_dir, ["*.json"], "data", ".r2_data_large_state.json",
        exclude_fn=lambda f: not _is_data_large_file(f), label="data-large",
        checkpoint_every=5,
        # 本通道 marker/state 由两个调用方共享(turnover 21:10 / async 21:31+),
        # marker 残留时按进度续传, 不再整轮全量重传(#360)。
        resume_on_stale_marker=True,
        on_fail=_channel_on_fail(
            "data-large", "upload-data-large", "data",
            "(signal_kelly_trades.json 主档/overfit_monitor*/大 range {id}-{all,5y,3y}.json "
            "为首页走势图/过拟合监控/模拟回测主档数据源)"))
    # #397: 台账消费闭环补口(详见 _record_standalone_gate_closure docstring)
    _record_standalone_gate_closure(uploaded_keys)
    # 清 CF 边缘缓存(同 cmd_upload_industry 模式):uploaded_keys 含 "data/" 前缀,
    # cache_prefix="/r2/" -> "/r2/data/{name}" 匹配 r2ProxyHandler cacheKey。
    # 不用 "/r2/data/" 否则双 data 致 purge 无效。
    # C补偿(2026-08-24 提速A+B+C+D): overfit_monitor*.json(主+ext)前端走 /data/ rewrite 原生 URL
    # 且已挪 MED 600s 缓存层(worker/headers.js dataCacheTtl), dataRewriteHandler 会写 edge cache,
    # cacheKey pathname = "/data/{name}" —— 必须用 cache_prefix="/" 清该路由, 原 "/r2/" 清不到
    # (不清则重演 2026-08-09 edge 4h 残留事故; 「重跑立即看」由本 purge 补偿保证)。
    _overfit_keys = [k for k in uploaded_keys if k.startswith("data/overfit_monitor")]
    _other_keys = [k for k in uploaded_keys if not k.startswith("data/overfit_monitor")]
    if _other_keys:
        purge_cache(_other_keys, cache_prefix="/r2/")
    if _overfit_keys:
        purge_cache(_overfit_keys, cache_prefix="/")


def purge_cache(r2_keys, cache_prefix="/", *, failed_keys=None):
    """上传后调 POST /api/purge-cache 清 CF 边缘缓存，让前端读最新数据。

    r2_keys: R2 key 列表（如 ["data/overview.json"] 或 ["industry/industry-all.json"]）。
    cache_prefix: CF edge cache key 前缀，需匹配 Worker 写缓存时的 cacheKey pathname：
      - "/" (默认): /data/ rewrite 路由，如 /data/overview.json（dataRewriteHandler）
      - "/r2/": /r2/ 代理路由，如 /r2/industry/industry-all.json（r2ProxyHandler）
    Worker purgeCacheHandler 用 url.origin + keyPath 构造 cacheKey 并 caches.default.delete，
    故 keyPath 需与 Handler 写缓存时 cacheKey 的 pathname 一致（含 /r2/ 前缀）。
    读 PURGE_SECRET env var（trade-data/.env）。Worker 侧需 wrangler secret put PURGE_SECRET。
    返回 bool；failed_keys 可接收未确认完成的完整缓存路径。失败不抛异常中断既有上传调用者，
    只有专用 purge CLI 消费返回值决定退出码。HTTP 200 也必须有完整批次回执。

    分批 purge（2026-08-09 定）：Worker purgeCacheHandler 串行 await caches.default.delete
    遍历所有 keys，一次性发 400+ keys 致 Worker 超时 500（CPU/wall time 限制）。
    分批发送，每批 PURGE_BATCH_SIZE 个 keys，批间 sleep PURGE_BATCH_SLEEP 秒，
    每批独立 POST 请求，避免单请求 key 数过多触发 Worker 超时。
    """
    cache_keys = [cache_prefix + k for k in r2_keys]
    if failed_keys is None:
        failed_keys = []
    if not cache_keys:
        print("ℹ 无需 purge 的 cache keys（空列表）")
        return True
    # #441(2026-12-25 dry-run 假演练修复): --dry-run 下 purge 也零网络外发。
    # purge_cache 走裸 http.client POST /api/purge-cache(非 s3_request), 不受上面 s3_request 短路覆盖,
    # 故此处单点短路: 打印将 purge 的 cache key(前缀+路径)后返回成功, 不发任何 POST。
    # globals().get 而非裸 _DRY_RUN: test_r2_purge_delivery 会 ast 抽出本函数在受限命名空间 exec(无 _DRY_RUN),
    # 见 _upload_glob 同款注释。缺省视为非 dry-run, 不误伤既有测试。
    if globals().get("_DRY_RUN", False):
        print(f"[dry-run] 将 purge {len(cache_keys)} 个 cache key(前缀 {cache_prefix}, 零网络写):")
        for k in cache_keys:
            print(f"  - {k}")
        return True
    secret = os.environ.get("PURGE_SECRET", "")
    if not secret:
        failed_keys.extend(cache_keys)
        print("PURGE_FAILED_KEYS: " + json.dumps(cache_keys, ensure_ascii=False))
        print("⚠ PURGE_SECRET 未设，跳过 cache purge（Worker /api/purge-cache 会 403）")
        # 告警（不静默跳过）：通知管理员 PURGE_SECRET 丢失，edge cache 未清将致前端读旧数据。
        # 同一进程只告警一次（一次 deploy 跑多个 upload 命令，避免邮件轰炸）。
        if not getattr(purge_cache, "_warned", False):
            purge_cache._warned = True
            try:
                sys.path.insert(0, str(ROOT / "scripts"))
                import notify  # noqa: E402
                notify.send(
                    "[告警] PURGE_SECRET 未设 cache purge 跳过",
                    "PURGE_SECRET 未设，upload_r2.py 跳过 /api/purge-cache，CF edge cache 旧版将残留至自然过期，"
                    "前端可能读到旧数据。请检查 trade/.env 与 trade-data/.env 是否含 PURGE_SECRET。"
                    "（根治 2026-08-09 手动部署丢失 PURGE_SECRET 致 edge cache 不清事故）",
                    from_prefix="[告警]",
                )
            except Exception as e:
                print(f"⚠ notify 告警发送失败（不阻塞）：{e}")
        return False

    # 分批 purge：每批 N 个 keys，避免单请求 key 数过多致 Worker 超时 500。
    # Worker purgeCacheHandler 串行 await caches.default.delete，400+ keys 超 Worker 时限。
    # 实测手动 purge 3 keys 成功(200 purged=3)，400+ 一次性 purge 超时 500。
    PURGE_BATCH_SIZE = 30   # 每批 keys 数（20-50 安全区间，避免 Worker 超时）
    PURGE_BATCH_SLEEP = 0.5  # 批间 sleep 秒（避免连续 POST 撞 CF 限流）

    total_keys = len(cache_keys)
    batches = [cache_keys[i:i + PURGE_BATCH_SIZE]
               for i in range(0, total_keys, PURGE_BATCH_SIZE)]
    total_batches = len(batches)
    total_purged = 0
    failed_batches = 0

    print(f"→ Cache purge 分批: {total_keys} keys / {total_batches} 批 "
          f"(每批 {PURGE_BATCH_SIZE} keys, 间隔 {PURGE_BATCH_SLEEP}s)")

    # 批次级重试（2026-08-23 防再犯）：偶发网络抖动/Worker 瞬时 5xx 会致单批失败即告警
    # （实测 2026-08-23 20:30 fetch_news 单批 11 keys 全失败、前后批次均正常=瞬时故障），
    # 失败批原样重试 PURGE_RETRY 次（退避递增），仍失败才计 failed_batches 触发告警。
    PURGE_RETRY = 2          # 每批失败后重试次数（首发 + 2 重试 = 最多 3 次）
    PURGE_RETRY_BACKOFF = 1  # 首次重试退避秒数，第 n 次重试退避 n * PURGE_RETRY_BACKOFF

    for idx, batch in enumerate(batches, 1):
        body = json.dumps({"secret": secret, "keys": batch}).encode()
        purged = None
        last_err = ""
        attempts = PURGE_RETRY + 1
        for attempt in range(attempts):
            _work_budget_check("purge-attempt")
            conn = None
            try:
                conn = http.client.HTTPSConnection("ss.fx8.store", timeout=_effective_request_timeout(), context=_CTX)
                conn.request("POST", "/api/purge-cache", body=body,
                             headers={"Content-Type": "application/json"})
                if _WORK_DEADLINE is not None:
                    _work_budget_check("purge-response-headers")
                    _set_conn_timeout(conn)
                resp = conn.getresponse()
                data = (_read_with_progress(resp, "purge-response", conn=conn)
                        if _WORK_DEADLINE is not None else resp.read()).decode()
                if resp.status == 200:
                    # Worker 计的是已处理的删除请求（缓存本来不存在也算完成）。
                    # 不完整回执无法确定哪些键失败，保守重试整批，最后保留整批身份。
                    j = json.loads(data)
                    if (isinstance(j, dict) and type(j.get("purged")) is int
                            and type(j.get("total")) is int
                            and j["purged"] == j["total"] == len(batch)):
                        purged = j["purged"]
                        break
                    last_err = "HTTP 200 但批次回执不完整"
                else:
                    last_err = f"HTTP {resp.status} {data[:200]}"
            except Exception as e:
                last_err = f"{type(e).__name__}: {e}"
            finally:
                if conn is not None:
                    conn.close()
            if attempt < attempts - 1:
                _work_sleep(PURGE_RETRY_BACKOFF * (attempt + 1))
        if purged is not None:
            total_purged += purged
            retried = f"（重试{attempt}次后成功）" if attempt > 0 else ""
            print(f"  ✓ 批次 {idx}/{total_batches}: purged={purged} "
                  f"(累计 {total_purged}/{total_keys}){retried}")
        else:
            failed_batches += 1
            failed_keys.extend(batch)
            print(f"  ⚠ 批次 {idx}/{total_batches} failed after {attempts} 次尝试: "
                  f"{last_err}")
        # 批间 sleep（最后一批不 sleep）
        if idx < total_batches:
            _work_sleep(PURGE_BATCH_SLEEP)

    # 汇总
    if failed_batches == 0:
        print(f"✓ Cache purge 完成: 全部 {total_batches} 批成功, "
              f"共 purged {total_purged}/{total_keys} keys")
    else:
        print(f"⚠ Cache purge 部分失败: {failed_batches}/{total_batches} 批失败, "
              f"已 purged {total_purged}/{total_keys} keys（edge cache 部分残留）")
        # 告警（防轰炸）：通知管理员 cache purge 部分失败，edge cache 残留致前端可能读旧数据。
        # dedup_key=purge_batch_fail 跨进程去重（check_dedup/update_dedup 持久化到
        # data/notify_dedup.json），一次 deploy 跑多个 upload 命令 30min 内只告警一次。
        try:
            sys.path.insert(0, str(ROOT / "scripts"))
            import notify  # noqa: E402
            _dedup_key = "purge_batch_fail"
            _dedup_window = 1800  # 30min 内不重复告警
            if not notify.check_dedup(_dedup_key, _dedup_window):
                notify.send(
                    "[告警] Cache purge 部分失败 edge cache 残留",
                    f"upload_r2.py cache purge 部分失败: {failed_batches}/{total_batches} 批失败, "
                    f"已 purged {total_purged}/{total_keys} keys。CF edge cache 部分残留, "
                    f"前端可能读到旧数据。请查 upload_r2 日志看失败批次详情（HTTP status/异常）。"
                    f"（R2 审计 P2-1: 分批 purge 失败告警）",
                    from_prefix="[告警]",
                )
                notify.update_dedup(_dedup_key)
        except Exception as e:
            print(f"⚠ notify 告警发送失败（不阻塞）：{e}")
    if failed_batches:
        print("PURGE_FAILED_KEYS: " + json.dumps(failed_keys, ensure_ascii=False))
    return failed_batches == 0


def cmd_upload_all_data(publication_lock_held=False):
    """上传 static-site/data/ 下所有小 .json 文件到 R2 data/ 前缀(阶段1a 双写准备)。

    为 R2 迁移阶段2(Worker /data/->R2 rewrite)准备全量 R2 数据。
    排除已在独立命令处理的文件(避免双副本上传):
      - index/ lab/ trade_sim/ 子目录: *.json glob 不递归,天然不匹配
      - industry-* (upload-industry -> industry/ 前缀)
      - public_fund* (upload-public-fund -> public_fund/ 前缀)
      - offshore_fund* (upload-offshore-fund -> offshore_fund/ 前缀; 定时链已停用 P2-15, exclude 保留防手动场景双副本)
      - fund_score* (upload-fund-score -> fund_score/ 前缀 + data/ 前缀双写, #438; 本命令不再接管, 防抢写)
      - etf_score_list* (upload-etf-score -> data/ 前缀,独立命令已处理)
      - signal_kelly_trades* (>=1MB,upload-data-large 已覆盖,防双副本)
      - simtrade.json (单一 owner = upload-data-files 导出链,永久排除; 2026-12-24 P0-5c F2:
        导出链可行性闸门 FAIL 时 R2 须保留上一份可信 JSON, all-data 14 天 TTL 后接管会破坏该语义)
      - signal_kelly_trades_parts/ 子目录(upload-kelly-parts 独立命令; *.json glob 不递归天然不匹配,此处记录防漏)
      - signal_kelly_snapshots/ 子目录(upload-kelly-snapshots 独立命令; *.json glob 不递归天然不匹配,此处记录防漏)
      - 大 range 文件 *-{all,5y,3y}.json (upload-data-large -> data/ 前缀)
      - **>=1MB 或 overfit_monitor 前缀**(upload-data-large 已覆盖, 2026-09-15 修双传 §1.1:
        原口径漏排 >=1MB 文件, 与 data-large 每天双传同 key ~34MB; 现两命令文件集互斥)
      - .gz 不再生成(CF 自动 br 压缩替代),只传 *.json pattern
      - feed.xml: 非 .json,*.json glob 天然不匹配
    2026-09-15 迁增量引擎(A 档整文件 md5): purge 只清本次实际上传 key(未变化文件 R2 已最新)。
    #212(2026-10-07): 失败 loud 化(on_fail → _notify_channel_upload_fail, 见 _channel_on_fail);
    此前该通道无任何 deterministic 告警, 用户侧静默。

    A 方案 B0-1(2026-10-23): 再排除「独立链产物台账内且未过期」的 key(_active_standalone_keys)。
    背景: data-files 与 all-data 的取件范围有真实重叠(nextday_plan / schedule_stats /
    signal_kelly_day_snapshot 等), 同 key 两个写入者; 小文件通道独立上锁后两者可能在同秒并发写
    (last-writer-wins, 最坏写回一版旧内容 = 数据新鲜度问题)。台账即「这些 key 归 data-files 管」
    的权威声明 ⇒ 两边集合结构性拆开。台账缺失/读失败 ⇒ _active_standalone_keys 返回空集,
    行为完全回到改动前(不跳过任何文件), 不会因台账异常少传。
    过期规则: 条目超 R2_STANDALONE_KEY_TTL_DAYS(默认 14 天)未再被 data-files 登记 ⇒ 失效,
    本通道重新接管(防「某 key 停传后 all-data 永久跳过」的新型漏传, 方案 §2.6(d))。
    """
    data_dir = STATIC_DIR / "data"
    _active_standalone = _active_standalone_keys()
    _proof = load_run_proof(os.environ.get("R2_EXPORT_PROOF_PATH"),
                            os.environ.get("R2_EXPORT_RUN_ID"), STATIC_DIR) if publication_lock_held else {}

    batch_id, pending_contexts = load_pending_contexts(
        os.environ.get("R2_EXPORT_PENDING_BATCH"), STATIC_DIR) if publication_lock_held else (None, [])
    proof_sets = [_proof] + [outputs for _, outputs in pending_contexts]
    confirmed = {}

    def _authorized_shared(f, payload=None):
        try:
            body = f.read_bytes() if payload is None else payload
            return any(proof_matches(f, body, evidence, STATIC_DIR) for evidence in proof_sets)
        except OSError:
            return False

    def _validate_shared_payload(f, payload):
        key = f"data/{f.relative_to(data_dir).as_posix()}"
        return key not in _active_standalone or _authorized_shared(f, payload)

    def _exclude_small(f):
        return (_is_all_data_excluded(f)
                or (f"data/{f.relative_to(data_dir).as_posix()}" in _active_standalone
                    and not _authorized_shared(f)))

    _, _, _, uploaded_keys = _incremental_upload(
        data_dir, ["*.json"], "data", ".r2_all_data_state.json",
        exclude_fn=_exclude_small, label="all-data",
        payload_validator=_validate_shared_payload, confirmed_out=confirmed,
        force_verify_fn=lambda f: (f"data/{f.relative_to(data_dir).as_posix()}" in _active_standalone
                                   and _authorized_shared(f)),
        on_fail=_channel_on_fail(
            "all-data", "upload-all-data", "data",
            "(board_etf_map/daily_brief*/signal_stats/news_digest 等为首页 AI 建议/每日前瞻/"
            "信号统计/新闻看板数据源)"))
    # #397: 台账消费闭环补口(详见 _record_standalone_gate_closure docstring)—— signal_stats/
    # signal_freq 的正主上传=本通道(deploy all-data 段), 原先上传成功不写台账, per-key ts
    # 停在历史 ⇒ 时窗门控误判「正主当日未跑」。实际上传成功即登记(幂等)。
    _record_standalone_gate_closure(uploaded_keys)
    # 阶段2：上传成功后清 CF 边缘缓存（purge_cache 失败不中断; 只 purge 本次实际上传 key）
    purge_cache(uploaded_keys)
    result_path = os.environ.get("R2_EXPORT_CONTEXT_RESULT_PATH")
    if result_path and batch_id:
        outcomes = []
        for row, requested in pending_contexts:
            states = []
            for name, expected in requested.items():
                f = data_dir / name
                if f"data/{name}" not in _active_standalone or _is_all_data_excluded(f):
                    continue  # existing other data channels complete before queue ack
                actual = confirmed.get(name)
                if actual == expected:
                    states.append("done")
                elif actual is not None and any(other.get(name) == actual for other in proof_sets):
                    states.append("superseded")  # current canonical bytes proved by another real request
                else:
                    states.append("pending")
            if "pending" not in states:
                outcomes.append({"id": row["id"], "proof_sha256": row["proof_sha256"],
                                 "state": "superseded" if "superseded" in states else "done"})
        from util_atomic import atomic_write_json
        atomic_write_json(result_path, {"batch_id": batch_id, "outcomes": outcomes}, mode=0o600)


# turnover 独立重导的闭合集合；不受全站大小阈值、glob 或未来新产物影响。
# boot 内嵌 overview，signals_today 是 export_boot 拆出的首屏一跳依赖。
_TURNOVER_UPLOAD_FILES = {
    "small": ("overview.json", "boot.json", "signals_today.json",
              "a-stock-3m.json", "a-stock-6m.json", "a-stock-1y.json"),
    "large": ("a-stock-3y.json", "a-stock-5y.json", "a-stock-all.json"),
}


def cmd_upload_turnover(scope):
    """只发布 turnover 产物，复用增量/备份/ETag/断点引擎。

    两个范围各自持有专属 state/marker/checkpoint，绝不借用或清理全站状态。
    首跑仍遵守 ALLOW_FULL_UPLOAD 门禁，由部署方确认源树后显式放行。
    """
    if scope not in _TURNOVER_UPLOAD_FILES:
        sys.exit("用法: upload-turnover <small|large>")
    _guard_upload_intraday()
    data_dir = STATIC_DIR / "data"
    # 每一段都校验整个闭合集合，防上游导出缺件却把半套当交付成功。
    required = sum(_TURNOVER_UPLOAD_FILES.values(), ())
    missing = [name for name in required if not (data_dir / name).is_file()]
    if missing:
        sys.exit("[turnover] 缺少必要产物: " + ", ".join(missing))
    files = _TURNOVER_UPLOAD_FILES[scope]
    prior_env = {k: os.environ.get(k) for k in ("R2_EXPORT_RUN_ID", "R2_EXPORT_PROOF_PATH")}
    proof = {}
    try:
        run_id = os.environ.get("OPS_BUSINESS_RUN") or os.environ.get("INVOCATION_ID")
        proof_path = os.environ.get("OPS_TURNOVER_PROOF")
        if run_id and proof_path:
            os.environ["R2_EXPORT_RUN_ID"] = run_id
            os.environ["R2_EXPORT_PROOF_PATH"] = proof_path
            proof = load_run_proof(proof_path, run_id, STATIC_DIR)
        options = {}
        if proof:
            # 每一轮同run必须实际确认，包括本地未变、checkpoint已完成的文件。
            options = {"payload_validator": lambda f, body: proof_matches(f, body, proof, STATIC_DIR),
                       "force_verify_fn": lambda f: True}
        _incremental_upload(
            data_dir, files, "data", f".r2_turnover_{scope}_state.json",
            label=f"turnover-{scope}", checkpoint_every=0 if proof else 1,
            resume_on_stale_marker=True, **options)
    finally:
        for name, value in prior_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
    if _DRY_RUN:
        return
    keys = [f"data/{name}" for name in files]
    _record_standalone_keys(keys)
    # 成功重入也清整段缓存：上轮可能 PUT/写状态后、purge 前被中断。
    # /data rewrite 与 /r2/data 两条读取路由都覆盖(大 range 常走后者)。
    purge_cache(keys, cache_prefix="/")
    purge_cache(keys, cache_prefix="/r2/")


def cmd_upload_intraday():
    """上传 intraday 盘中更新的数据文件到 R2 data/ 前缀(阶段1b 双写)。

    intraday_snapshot.sh 每10分钟跑,更新以下文件(对应 git push DATA_FILES 列表):
    - intraday_snapshot/overview/summary/summary_history/notifications/boot/schedule_stats
    - a-stock/hk/global/sentiment 的 3m/6m/1y
    - etf_national_team 的 1m/3m/6m/1y
    只传 .json(CF 自动 br 压缩)。8线程并发,~23文件秒级完成。
    index/ 已由 upload-index(intraday_snapshot.sh L249 独立调用)处理,不在此上传。
    部分文件可能不存在(notifications/summary_history 某些时点未生成),_upload_glob 自动过滤。

    盘中手动跑必须显式 REPO=/Users/linhuichen/code/trade-data(缺省 STATIC_DIR 回退 trade 侧旧库,
    会覆盖 R2,见顶部 _guard_upload_intraday 注释)。定时链路(intraday_snapshot.sh)已显式 export REPO。
    方案4一致性兜底已废弃(结构性死閪,见其废弃注释),实际拦截由 _guard_upload_intraday 单一承担。
    """
    _guard_upload_intraday()
    data_dir = STATIC_DIR / "data"
    files = [
        "intraday_snapshot.json", "overview.json", "summary.json",
        "summary_history.json", "notifications.json", "boot.json",
        "signals_today.json",   # C3(2026-10-17) 拆产物: 与 boot/overview 同批盘中重出, 否则信号卡盘中停在 T-1
        "schedule_stats.json",
        # 大盘结构套件（2026-08-19 修复：随 intraday _recompute_scores 盘中重算后一并上传 R2，
        # 否则前端 position/ma_alignment/ad_line/new_high_low/volume_ratio 卡盘中停在 T-1，
        # 与情绪分/恐贪不同步；edge TTL=60s(_data_cache_ttl L837) 上传即近乎实时可见）
        "position.json", "ma_alignment.json", "ad_line.json",
        "new_high_low.json", "volume_ratio.json",
        "a-stock-3m.json", "a-stock-6m.json", "a-stock-1y.json",
        "hk-3m.json", "hk-6m.json", "hk-1y.json",
        "global-3m.json", "global-6m.json", "global-1y.json",
        "sentiment-3m.json", "sentiment-6m.json", "sentiment-1y.json",
        "etf_national_team-1m.json", "etf_national_team-3m.json",
        "etf_national_team-6m.json", "etf_national_team-1y.json",
    ]
    ok, total, _, _ = _upload_glob(data_dir, files, "data")
    if total == 0:
        print(f"⚠ 无 intraday 文件: {data_dir}")
        return
    if ok != total:
        sys.exit(1)
    # #188 (2026-10-05): intraday 同为「不经通道状态的独立上传点」(走 _upload_glob 不写
    # .r2_*_state.json) ⇒ 其 key 天然不在 verify-r2 平日 changed 里。登记进独立链产物清单,
    # 让 verify-r2 平日也覆盖(与 upload-data-files 同类根治; 前端 overview/情绪分等展示位
    # 靠 intraday 直传 R2, 若链路静默停传, 旧实现要等周日全量才发现)。
    _record_standalone_keys(f"data/{f}" for f in files if (data_dir / f).exists())
    # 阶段2：上传成功后清 CF 边缘缓存（purge_cache 失败不中断）
    purge_keys = [f"data/{f}" for f in files if (data_dir / f).exists()]
    purge_cache(purge_keys)


# ---- 独立 upload-data-files 链产物登记(#188, 2026-10-05) ----
# 背景: verify-r2 平日只对账「各通道状态文件 .r2_<ch>_state.json 的 changed 字段」。而
# upload-data-files 是「脱离 deploy 主链的独立上传点」(s06 20:35 / nextday_plan 22:30 /
# daily_brief 20:40 / intraday / schedule_stats / feed.xml 等), 走 _upload_glob 不写任何
# 通道状态 ⇒ 这些产物天然落在 changed 之外: 平日 verify-r2 只能靠全池均匀抽样撞运气, 存量
# 缺口(状态已记新指纹但 R2 旧/缺)要等周日全量对账才兜。事故: s06 kelly_mode_s06_state.json
# 09-30 生成版 R2 停在 09-24 版(09-29/09-30 链被 systemd 杀在 R2 段), 直到 10-04 周日
# verify-r2 全量才补传(「自动补传 1 个」), 期间 deploy 的 s06 机检因「本地新鲜短路只验本地」
# 全打假绿。根治(举一反三, 自动覆盖当前+将来所有独立上传链产物, 不靠逐文件硬编码清单):
# 每次 upload-data-files 实际上传成功后把 R2 key 登记进固定清单 data/.r2_standalone_keys.json
# (去重 set, 跨天持久); verify-r2 平日无条件把这些 key 纳入对账对象。
_STANDALONE_KEYS_NAME = ".r2_standalone_keys.json"
# 台账状态码(#188 P2-1, 2026-10-05): 非 ok = 平日对账覆盖静默退化为空集, 必须显式发声
_LEDGER_OK, _LEDGER_MISSING, _LEDGER_CORRUPT = "ok", "missing", "corrupt"
# ---- 台账条目过期规则(A 方案 §2.6(d) B0-1 配套, 2026-10-23) ----
# 背景: A 方案让 upload-all-data 跳过「台账内 key」(结构性拆开与 upload-data-files 的同 key
# 双写者)。台账只增不减 ⇒ 某 key 哪天不再由 data-files 上传, all-data 会永久跳过它 = 新型漏传。
# 故条目必须带「最后一次被 data-files 更新时刻」, 超过 TTL 未更新 ⇒ 失效(交回 all-data 覆盖)。
# TTL 取值依据: data-files 现有调用链里最长间隔是周链(≤7 天; s06/nextday/daily_brief/feed/
# intraday 均为每日甚至每 10 分钟)⇒ 14 天 = 2 个周链周期, 既容忍「周末不跑」也不容忍长期停更。
# ⚠️ 诚实标注: 方案文档(§2.6(d))只写「≥N 天未更新则失效」, **未给出 N 的数值**; 本实现取
# 14 天并以 env 覆盖, 已在上报里单列为「待主控/用户确认的取舍」, 改值只动一个 env 即可。
_STANDALONE_KEY_TTL_ENV = "R2_STANDALONE_KEY_TTL_DAYS"
_STANDALONE_KEY_TTL_DAYS = 14
_STANDALONE_TS_FMT = "%Y-%m-%d %H:%M:%S"


def _standalone_keys_path() -> Path:
    """独立链产物 key 台账路径(与各通道状态文件同目录 REPO/data, untracked 不进 git)。

    该目录由 deploy.sh 段1 的 `rsync -a`(无 --delete)双向传递, 台账不会随部署被清(见报告已知边界)。
    """
    return STATIC_DIR.parent / "data" / _STANDALONE_KEYS_NAME


def _standalone_key_ttl_days() -> int:
    """台账条目有效期(天): env R2_STANDALONE_KEY_TTL_DAYS 覆盖, 非法/负数回默认。

    A 方案 B0-1 配套(见常量注释)。改这个值只影响「all-data 是否跳过该 key」,
    不影响 verify-r2 的对账覆盖面, 也不影响任何上传正确性。
    """
    try:
        val = int(os.environ.get(_STANDALONE_KEY_TTL_ENV, str(_STANDALONE_KEY_TTL_DAYS)))
    except ValueError:
        return _STANDALONE_KEY_TTL_DAYS
    return val if val > 0 else _STANDALONE_KEY_TTL_DAYS


def _parse_standalone_ts(value):
    """解析台账时间戳; 支持 'YYYY-mm-dd HH:MM:SS' 与 epoch 秒。解析不了 → None。"""
    if value is None:
        return None
    try:
        return datetime.datetime.strptime(str(value), _STANDALONE_TS_FMT)
    except (TypeError, ValueError):
        pass
    try:
        return datetime.datetime.fromtimestamp(float(value))
    except (TypeError, ValueError, OSError):
        return None


def _ledger_file_mtime(p: Path):
    """台账文件 mtime(epoch 秒); 取不到返回 None(旧 list 迁移据此定时间基准)。"""
    try:
        return p.stat().st_mtime
    except OSError:
        return None


def _legacy_ledger_ts(p: Path):
    """旧 list 格式迁移用的条目时间基准 = 台账文件 mtime(格式化串); 取不到 ⇒ None(= 立即过期)。

    取舍(审查建议 1, 2026-10-23): 旧条目正是最可能陈旧的存量, 而旧实现把 ts=None 当
    「永久有效」⇒ 这批条目**永不过期**, 与「过期防永久跳过」的设计意图恰好相反。
    故迁移时给合理基准(mtime), 取不到 mtime 就按「立即过期」处理 —— 宁可多传一次
    (交回 all-data 覆盖), 不可永久跳过。台账刚迁移时 mtime≈今天 ⇒ 条目仍有效, 不会一把全过期。

    实现用 `time.strftime + localtime`(与本文件其它 updated_at 时间戳同款, 不引入
    `datetime.datetime` 依赖): 本机/云上本地时区与 `_now()` 的 Asia/Shanghai 最多差 8h,
    相对 14 天 TTL 可忽略, 且偏差方向是「偏早过期」(= 多传一次, 安全方向)。
    """
    mtime = _ledger_file_mtime(p)
    if mtime is None:
        return None
    try:
        return time.strftime(_STANDALONE_TS_FMT, time.localtime(mtime))
    except (OverflowError, OSError, ValueError):
        return None


def _load_standalone_ledger(warn: bool = True):
    """读独立链产物台账, 返回 (ledger: dict[key, ts|None], state, migrated_legacy)。

    磁盘格式两种都认(向后兼容):
      - dict  {key: "YYYY-mm-dd HH:MM:SS"}  ← 2026-10-23 起由 _record_standalone_keys 写出
      - list  [key, ...]                    ← 旧格式: ts = 台账文件 mtime(取不到 ⇒ None,
                                              按「立即过期」处理); 下一次
                                              _record_standalone_keys 会落成 dict
    state 语义/告警文案与旧 _load_standalone_keys 逐字一致(#188 P2-1: 非 ok 必须显式发声)。
    """
    p = _standalone_keys_path()
    if not p.exists():
        if warn:
            print(f"⚠ 独立链产物 key 台账不存在({p}) — 平日对账暂退回旧行为(抽样/周日); "
                  f"正常应由 upload-data-files/intraday 每次上传成功自动登记", file=sys.stderr)
        return {}, _LEDGER_MISSING, False
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        if warn:
            print(f"⚠ 独立链产物 key 台账损坏({p}): {e} — 平日对账退回旧行为, 待下次上传重新登记", file=sys.stderr)
        return {}, _LEDGER_CORRUPT, False
    if isinstance(raw, dict):
        ledger = {str(k): v for k, v in raw.items()}
        migrated = False
    elif isinstance(raw, list):
        # 旧 list 格式: 条目时间基准 = 台账文件 mtime(取不到 ⇒ None ⇒ 立即过期)。
        # 不可沿用「None = 永久有效」——旧条目正是最可能陈旧的存量(审查建议 1)。
        legacy_ts = _legacy_ledger_ts(p)
        ledger = {str(x): legacy_ts for x in raw}
        migrated = True
    else:
        if warn:
            print(f"⚠ 独立链产物 key 台账格式异常({p}): {type(raw).__name__} — 平日对账退回旧行为", file=sys.stderr)
        return {}, _LEDGER_CORRUPT, False
    if not ledger:
        if warn:
            print(f"⚠ 独立链产物 key 台账为空({p}) — 平日对账暂退回旧行为; "
                  f"若非首次冷启动(尚无任一独立链产物上传成功)则疑台账被清空", file=sys.stderr)
        return {}, _LEDGER_MISSING, migrated
    return ledger, _LEDGER_OK, migrated


def _standalone_entry_active(ts, now, ttl_days: int) -> bool:
    """台账条目是否仍在有效期内(用于 all-data 跳过判定)。

    ts=None(无可用时间基准: 旧 list 且台账 mtime 取不到, 或台账值写成 null)⇒ **过期**。
    旧实现这里 return True(永久有效), 与「过期防永久跳过」的设计意图相反(审查建议 1):
    漏传是本方案要防的新型风险, 宁可多传一次也不能无限期跳过。
    时间戳解析不了 ⇒ 同样按过期处理并打 stderr。
    """
    if ts is None:
        print("⚠ 独立链产物台账条目无可用时间基准, 按过期处理(交回 all-data 覆盖)",
              file=sys.stderr)
        return False
    when = _parse_standalone_ts(ts)
    if when is None:
        print(f"⚠ 独立链产物台账条目时间戳不可解析({ts!r}), 按过期处理(交回 all-data 覆盖)",
              file=sys.stderr)
        return False
    # 时区归一: 台账只存「YYYY-mm-dd HH:MM:SS」(不带 tz), 而 _now() 生产态返回
    # Asia/Shanghai 的 **aware** datetime(zoneinfo 缺失时才 naive)⇒ 直接相减会
    # TypeError(offset-naive vs offset-aware)。统一按 now 的时区解释台账时间。
    if when.tzinfo is None and now.tzinfo is not None:
        when = when.replace(tzinfo=now.tzinfo)
    elif when.tzinfo is not None and now.tzinfo is None:
        now = now.replace(tzinfo=when.tzinfo)
    return (now - when) <= datetime.timedelta(days=ttl_days)


def _active_standalone_keys(now=None) -> set:
    """返回「仍在有效期内的独立链产物 key 集合」(all-data 据此跳过, 方案 A §2.6(d) B0-1)。

    只读、失败降级为空集(读不到台账 = 不跳过任何文件 = 维持改动前的 all-data 行为)。
    """
    ledger, _state, _migrated = _load_standalone_ledger(warn=False)
    if not ledger:
        return set()
    now = now or _now()
    ttl_days = _standalone_key_ttl_days()
    return {k for k, ts in ledger.items() if _standalone_entry_active(ts, now, ttl_days)}


def _record_standalone_keys(keys) -> None:
    """把独立上传链产物 R2 key 登记进固定台账(死键过滤 + 去重合并 + 原子写 + flock; 失败不阻断上传)。

    keys: 可迭代的 R2 key(含 "data/" 前缀)。台账缺失/损坏按空集重建。
    写失败只打印告警——登记属「检查侧辅助」, 不能反过来阻断上传主链。

    #188 P2-2(2026-10-05): 登记前按「verify-r2 扫描实际能触及」过滤(_reconcilable_keys_for),
    不收「永远对不上」的死键(如无任何通道 glob 覆盖的子目录键、data/feed.xml 非 .json)
    ——否则台账里这些 key 平日恒判缺失 → 每天重复补传 + 告警噪音(与被修的病同族: 假信号)。
    注(#193 2026-10-05): data/news_digest/... 归档键现由 news-digest 通道覆盖 = 可对账, 不再属死键。
    #188 P3-2(2026-10-05): 读-改-写用 flock 串行化(台账为跨进程共享文件: intraday 每 10min /
    deploy / s06 主链均会写), 防极端并发窗口丢更新(丢失的 key 次日重登记可自愈, 但锁成本极低)。
    A 方案 B0-1(2026-10-23): 每条目带「最后一次登记时刻」(dict 格式), 供 all-data 侧做过期判定;
    写侧顺手清理超 TTL 的旧条目(交回 all-data 覆盖), 防台账只增不减致新型漏传。旧 list 格式
    读侧兼容(条目时间基准=台账文件 mtime; 取不到 mtime ⇒ 按过期处理), 本函数下一次写出即落成 dict。
    """
    p = _standalone_keys_path()
    try:
        keys = {str(k) for k in keys}
        # 死键过滤: 只登记 verify-r2 平日扫描真能触及的 key
        reconcilable = _reconcilable_keys_for(keys)
        dead = keys - reconcilable
        if dead:
            print(f"⚠ 独立链产物登记: {len(dead)} 个 key verify-r2 扫描扫不到, 已跳过(不进台账): "
                  f"{_fmt_name_list(sorted(dead))}", file=sys.stderr)
        keys &= reconcilable
        if not keys:
            return
        now = _now()
        now_str = now.strftime(_STANDALONE_TS_FMT)
        ttl_days = _standalone_key_ttl_days()
        p.parent.mkdir(parents=True, exist_ok=True)
        lock_path = p.with_name(p.name + ".lock")
        with open(lock_path, "a+", encoding="utf-8") as _lf:
            fcntl.flock(_lf.fileno(), fcntl.LOCK_EX)
            try:
                ledger, _state, migrated_legacy = _load_standalone_ledger(warn=False)
                merged = dict(ledger)
                for k in keys:
                    merged[k] = now_str
                # 过期清理: 本次未登记且超 TTL 的条目移出台账 ⇒ 该 key 重新归 all-data 覆盖
                merged = {k: v for k, v in merged.items()
                          if k in keys or _standalone_entry_active(v, now, ttl_days)}
                if merged == ledger and not migrated_legacy:
                    return
                tmp = p.with_name(p.name + ".tmp")
                tmp.write_text(json.dumps(merged, ensure_ascii=False, sort_keys=True), encoding="utf-8")
                os.replace(tmp, p)
            finally:
                fcntl.flock(_lf.fileno(), fcntl.LOCK_UN)
    except OSError as e:
        print(f"⚠ 独立链产物 key 登记失败(不影响上传): {e}", file=sys.stderr)


# #397(2026-12-19) 台账消费闭环补口(调研报告 §五.风险2 推荐处置): 这两个 key 的
# 「正主上传链」= deploy R2 段的 all-data/data-large 通道(runner 17:50 生成, deploy 上传),
# 不经 upload-data-files / turnover / intraday 三个既有登记点 ⇒ 台账 per-key ts 停在历史,
# verify-r2 时窗门控(_standalone_primary_uploaded_today)会把它们误判「正主当日未跑」压报。
# 本通道族实际上传成功即登记(幂等, 一处收尾调用); 只收这两个 key, 其余 all-data 对象各有
# 正主登记链, 不扩面。
_STANDALONE_GATE_CLOSURE_KEYS = frozenset({"data/signal_stats.json", "data/signal_freq.json"})


def _record_standalone_gate_closure(uploaded_keys) -> None:
    """all-data / data-large 收尾: 实际上传成功的 signal_stats/signal_freq 补登记台账(#397)。

    只登记本轮**实际上传成功**的 key(增量引擎返回值; 内容未变不上传也不登记 —— 该场景
    R2 与本地一致无 mismatch, 门控无消费需求)。_record_standalone_keys 内部已有死键过滤/
    flock+原子写/失败不阻断, 此处不另造兜底。
    """
    hits = [k for k in uploaded_keys if k in _STANDALONE_GATE_CLOSURE_KEYS]
    if hits:
        _record_standalone_keys(hits)


# ---- 2026-10-11 告警降噪(②): verify-r2 独立链产物脱节「小规模偶发补传 ⇒ 仅日志」 ----
# 背景: 该产物存在多个「为读/为记/为刷」的生成点而上传点滞后, 对账窗口内本地版本被判比
# R2 新 → 正常偶发小规模补传即把代差兜平。旧实现只要 stale_standalone_names 非空就发
# notice(邮件+飞书), 10-10/10-11 各 2 轮 → 常态噪音。
# 改法: 正常小规模(数量/字节均低于阈值)且非连续多轮 ⇒ 只写 stderr 日志, 不发通知。
# 保留判据(不可一刀切静音): ①单轮规模超常(文件数 ≥ 阈值 或 字节 ≥ 阈值)或 ②连续多轮脱节
# (同一 24h 窗口内上一轮也脱节, 连续轮次 ≥ 阈值)⇒ 照常告警(真故障: 某链连续失败/被截断)。
# 阈值按数据自定(依据见 docs/ops/alert-denoise-exec-20261011.md §②): 历史常态轮脱节多为 1~2 个
# 小 json(数 KB~数百 KB); ≥3 个 或 ≥1 MiB 已明显偏离常态 = 疑真故障。
_STANDALONE_STALE_STATE_NAME = ".r2_standalone_stale_state.json"
_STALE_ALERT_COUNT_THRESHOLD = 3            # 单轮脱节文件数 ≥3 → 告警
_STALE_ALERT_BYTES_THRESHOLD = 1024 * 1024  # 单轮脱节合计字节 ≥1 MiB → 告警
_STALE_ALERT_CONSECUTIVE_THRESHOLD = 3      # 连续轮次 ≥3 → 告警
_STALE_CONSECUTIVE_WINDOW_HOURS = 24        # 「连续」判定窗口(相邻两轮间隔 ≤24h 才累计)


def _standalone_stale_state_path() -> Path:
    """脱节告警状态文件路径(与各通道状态文件同目录 REPO/data, untracked 不进 git)。"""
    return STATIC_DIR.parent / "data" / _STANDALONE_STALE_STATE_NAME


def _load_standalone_stale_state() -> dict:
    """读脱节告警状态; 缺失/损坏 → 空 dict(视为「上一轮无脱节」, fail-safe 不影响告警)。"""
    try:
        raw = json.loads(_standalone_stale_state_path().read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_standalone_stale_state(state: dict) -> None:
    """原子写脱节告警状态(失败只打日志, 不阻断对账主链)。"""
    p = _standalone_stale_state_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        os.replace(tmp, p)
    except OSError as e:
        print(f"⚠ 脱节告警状态写失败(不阻塞): {e}", file=sys.stderr)


def _compute_stale_consecutive_rounds(now_str: str, count: int, nbytes: int) -> int:
    """累加/重置「连续脱节轮次」并落状态文件, 返回本轮连续轮次数。

    连续 = 上一轮也有脱节(count>0)且相邻两轮间隔 ≤ _STALE_CONSECUTIVE_WINDOW_HOURS;
    本轮有脱节 → 上一轮非脱节/超窗 ⇒ 重置为 1, 否则累加。
    """
    prev = _load_standalone_stale_state()
    _consecutive = 1
    try:
        prev_ts = datetime.datetime.strptime(str(prev.get("last_round_ts", "")), "%Y-%m-%d %H:%M:%S")
        now_ts = datetime.datetime.strptime(now_str, "%Y-%m-%d %H:%M:%S")
        _prev_count = int(prev.get("last_count", 0) or 0)
        if _prev_count > 0 and (now_ts - prev_ts) <= datetime.timedelta(hours=_STALE_CONSECUTIVE_WINDOW_HOURS):
            _consecutive = int(prev.get("consecutive_rounds", 1) or 1) + 1
    except (ValueError, TypeError):
        _consecutive = 1
    _save_standalone_stale_state({
        "last_round_ts": now_str,
        "consecutive_rounds": _consecutive,
        "last_count": count,
        "last_bytes": nbytes,
    })
    return _consecutive


def _reset_stale_state_if_clean() -> None:
    """本轮无脱节 → 清零连续计数(仅在上一轮计数非 0 时写, 减少无谓 IO)。"""
    if int(_load_standalone_stale_state().get("consecutive_rounds", 0) or 0) > 0:
        _save_standalone_stale_state({
            "last_round_ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "consecutive_rounds": 0, "last_count": 0, "last_bytes": 0,
        })


def _load_standalone_keys(warn: bool = True):
    """读独立链产物 key 台账; 返回 (keys:set, state:str)。

    state ∈ {"ok","missing","corrupt"}(_LEDGER_*)。非 ok 一律打 stderr 显式告警(#188 P2-1):
    台账丢失/损坏/为空 = 平日对账覆盖静默退化为空集(退回「抽样 + 周日全量」旧行为), 属静默降级
    —— 绝不静默绿; 调用方(verify-r2)另发一条 dedup 告警兜底「台账丢了没人知道」。
    空 list 与文件缺失同归 missing: 均为「无可对账对象」, 正常应由各独立链上传成功自愈重建。

    warn(2026-10-11 hotfix): 上述 stderr 文案针对**平日增量**语义(full 全池覆盖不受台账影响)。
    full(周日)模式调用方传 warn=False —— 台账仅用于「独立链产物脱节」告警记名, 缺台账不降级
    覆盖面, 故不打「平日退回旧行为」误导文案。

    A 方案(2026-10-23): 实现移到 _load_standalone_ledger(dict 格式 + 向后兼容旧 list)。
    本函数语义与返回不变 = 「台账内全部 key」(**不做**过期过滤 —— verify-r2 覆盖面只增不减;
    过期只影响 all-data 是否跳过该 key, 见 _active_standalone_keys)。
    """
    ledger, state, _migrated = _load_standalone_ledger(warn=warn)
    return set(ledger), state


def _fmt_name_list(names, cap: int = 50) -> str:
    """把补传/不一致清单落成可查的文件名串(超 cap 截断并标注总数)。"""
    names = list(names)
    if len(names) <= cap:
        return ", ".join(names)
    return ", ".join(names[:cap]) + f", ...(共 {len(names)} 个)"


def cmd_upload_data_files(filenames, skip_if_same=False):
    """上传指定文件列表到 R2 data/ 前缀（阶段3：替代各脚本 git push 数据）。

    filenames: 文件名列表（如 ["schedule_stats.json", "global-3m.json"]），
    相对 STATIC_DIR/data/。上传到 R2 data/{filename}。
    部分文件不存在自动跳过（如 notifications.json 某些时点未生成）。
    上传后调 purge_cache 清 CF 边缘缓存。
    #188(2026-10-05): 上传成功后把 key 登记进 data/.r2_standalone_keys.json,
    使 verify-r2 平日常态对账这些「独立链产物」(否则它们不在通道状态 changed 里)。
    #212(2026-10-07): 失败 loud 化(命令级单点 _notify_channel_upload_fail, label="data-files");
    本命令 11 个调用方多数已 severe, 但 fapi_bj_width(print-only)/ intraday 单文件(echo)为静默路径,
    单点补齐覆盖全部调用方 ⇒ 对已有 severe 的调用方形成双告警(既有形态, 非 bug)。
    skip_if_same(2026-12-28, 调研 docs/ops/alert-triage-20261228.md 条2「收尾统一推」根治):
    PUT 前逐文件 HEAD 比 ETag, 与 R2 逐位一致(md5)的跳过 PUT+purge 并打印 SKIPPED_SAME
    标记行(供 push_schedule_stats.sh 判读「R2 已是最新」); 台账登记/失败 loud 化不变。
    背景: schedule_stats.json 本地写入方多(各任务尾部 gen_stats + monitor 每 15min 刷新)而
    R2 推送只挂靠 push_schedule_stats 常规任务尾部(一天几轮), backfill 等写入后无人推 ⇒
    verify-r2 对账连续多轮脱节告警每晚循环。统一收尾推 + 比对跳过 = 消除脱节本身, 不动
    verify-r2 判别逻辑(真脱节仍要能告警)。
    """
    data_dir = STATIC_DIR / "data"
    existing = [f for f in filenames if (data_dir / f).exists()]
    if not existing:
        print(f"⚠ 无文件: {filenames}")
        return
    ok, total, failed_rels, uploaded_keys = _upload_glob(
        data_dir, existing, "data", skip_if_same=skip_if_same)
    if ok != total:
        # #212(2026-10-07): 命令级单点 loud 化(照 #193 fund-score 样板)。本命令有 11 个调用方
        # (schedule_stats/feed.xml/北交所宽度/盘中凯利/lab_*/s06/nextday/daily_brief/gold_night/
        # kelly_intraday_rerun 等), 多数已 severe, 但 fapi_bj_width_export.py(print-only)与
        # intraday_snapshot.sh 的 signal_kelly_trades_intraday(echo-only)为静默路径 ⇒ 单点补齐
        # 即覆盖全部调用方(#193 设计精神: 根因单点修, 非逐 caller 打补丁)。对已有 severe 的
        # 调用方形成双告警 —— 属 #204 审认可的既有形态(通道级即时 + 收尾聚合, 键/窗口不同)。
        _notify_channel_upload_fail(
            "data-files", "upload-data-files", "data", ok, total, failed_rels,
            impact_note="(data/ 前缀下各调用方文件: schedule_stats/北交所宽度/盘中凯利/lab_*/"
                        "s06 状态/nextday_plan/feed.xml 等, 影响面随调用方而异)")
        sys.exit(1)
    # #188: 登记独立链产物 key(对账仍按 md5/ETag 逐位比, 只是把它们纳入平日对账对象)
    # (skip_if_same 跳过的文件也登记: 台账只记录「key 可对账」事实, 内容与 R2 一致)
    _record_standalone_keys(f"data/{f}" for f in existing)
    if skip_if_same:
        _uploaded = set(uploaded_keys or [])
        skipped_same = [f for f in existing if f"data/{f}" not in _uploaded]
        if skipped_same:
            print(f"⏭ skip-if-same: {len(skipped_same)} 个文件与 R2 一致, 跳过 PUT+purge"
                  f"(SKIPPED_SAME): {_fmt_name_list(skipped_same)}")
    # 阶段3：上传成功后清 CF 边缘缓存（purge_cache 失败不中断）。
    # 2026-12-28: purge 集从 existing 改为 uploaded_keys(本轮真 PUT 的 key)——
    # skip_if_same 跳过的文件 R2 内容未变, 边缘缓存里的就是正确字节, purge 属纯浪费;
    # 非 skip 调用方全成功时 uploaded_keys ≡ existing(行为零变化); --dry-run 下
    # uploaded_keys 为空 ⇒ purge 天然零网络写(顺带修掉 dry-run 仍真 purge 的漏网)。
    purge_keys = list(uploaded_keys or [])
    if purge_keys:
        purge_cache(purge_keys)


def _notify_protected_backup_deferred(summary):
    """旧版受保护备份补传仍失败 → 告警(§25: 备份失败不能静默)。

    主数据已发布, 此处只告警不改变发布 rc; 旧字节仍在本地 journal(次日发布自动重试)。
    24h 去重, 非 severe(走 [告警] 路由 alert 群), 不占用 critical 预算。
    ⚠️ 自测涉及本路径必须先打桩 notify(§18 L48 / memory notify-script-selftest-must-stub)。
    """
    try:
        sys.path.insert(0, str(ROOT / "scripts"))
        import notify  # noqa: E402
        dk = "r2_protected_backup_deferred"
        if notify.check_dedup(dk, 86400):
            return
        detail = "\n".join(summary.get("errors") or [])[:1500] or "无明细"
        result = notify.send(
            "[告警] R2 受保护旧版备份补传失败(主数据已发布)",
            f"主对象发布已完成、rc 不受影响; 但 protected-versions 旧版备份仍有 "
            f"{summary.get('failed', 0)} 个失败(本轮尝试 {summary.get('attempted', 0)} 个)。\n"
            f"影响: 旧版回滚副本尚未落到备份桶; 旧字节已保留本地 journal。\n"
            f"失败明细: {detail}\n"
            f"处置: 查备份桶凭据/网络后立即手动 "
            f"python scripts/overfit_monitor.py --publish-only 触发补传(可重复执行)",
            severe=False, from_prefix="[告警]",
        )
        # 审查 F2: 只有真实送达(任一渠道 True)或成功入摘要才占 24h 窗; 全渠道 False
        # 不得 update_dedup, 否则下一轮告警会被吞(与 verify-r2 同一判据 helper)。
        if _verify_r2_notification_handled(result):
            notify.update_dedup(dk)
        else:
            print("⚠ 备份补传告警未送达任何渠道(不占 24h 窗, 下轮继续尝试)", file=sys.stderr)
    except Exception as _exc:
        print(f"⚠ 备份补传告警发送失败(不阻塞): {_exc}", file=sys.stderr)


def backup_catchup(deadline=None):
    """主发布成功后的旧版受保护备份补传(2026-11-30 overfit 发布解耦)。

    独立预算/重试阶段: 只处理 journal 里 backup_state/pair_manifest_backup_state=deferred
    的 overfit pair 行; 失败只告警不抛(调用方 rc 不变)。normal 运行无 deferred 行时零 I/O。
    """
    try:
        safe = SafeWriter(globals())
        summary = safe.retry_deferred_backups(deadline)
    except (Exception, SystemExit) as exc:
        summary = {'attempted': 0, 'succeeded': 0, 'failed': 1, 'skipped': 0,
                   'errors': [f'{type(exc).__name__}: {exc}']}
    print('R2_BACKUP_CATCHUP: ' + json.dumps(summary, ensure_ascii=False), flush=True)
    if summary.get('failed'):
        _notify_protected_backup_deferred(summary)
    return summary


# ---- deploy 末尾统一 purge 低频文件(决策清单项5+项8, 2026-08-18) ----
# 背景: worker dataRewriteHandler 分层 TTL, 低频文件落 LOW_FREQ(3600s) 档。
#   CF 会把 3600s 实际拉长成 max-age=14400(4h) edge 残留, 上传时 purge 若失败/漏跑,
#   前端会读到最长 4h 的旧版。决策清单项5: deploy 末尾统一 purge 低频文件消除 4h 残留窗口;
#   项8: purge 失败 notify 告警(purge_cache 内部已对部分失败/无 secret 告警, 此处命令级失败由
#   deploy.sh 侧 notify 兜底)。
# 只 purge 低频档(3600s): 高频(60s)/关键(ttl=0)/MED(600s) 文件要么不缓存要么很快过期,
#   purge 无意义且浪费 R2 调用。低频档是 4h 残留的唯一来源。
#
# ⚠️ _data_cache_ttl 必须与 worker/headers.js dataCacheTtl 判定保持同步!
#   改 worker 分层 TTL 时同步改本函数, 否则 purge 集合与 edge 缓存实际残留集偏差(漏 purge 或多余)。
def _data_cache_ttl(pathname):
    """镜像 worker/headers.js dataCacheTtl 判定 /data/<name>.json 的 edge cache TTL 秒数。

    返回 0(no-cache)/60/600/3600(秒)。与 worker/headers.js dataCacheTtl 逐行对应。

    P3-1(2026-11-30) 补: worker 对首屏合同 boot/overview/signals_today 增加「收盘后窗口」TTL=300s
    (北京时间周末全天或 17:00-次日 08:30), 盘中仍 0。300 不落本函数的低频 3600 档 ⇒ 不靠本函数 purge;
    这三个文件每次重传时由各上传通道(upload-all-data / upload-turnover)对本次实际上传 key 调
    purge_cache(prefix="/") 清 /data/ rewrite 路由边缘缓存, 无旧版残留窗口。
    """
    import re as _re
    if _re.search(r'^/data/(?:overview|intraday_snapshot|board_etf_map|daily_brief|'
                  r'daily_brief_history|signal_kelly_backtest|signal_kelly_trades|'
                  r'overfit_monitor|news_digest|signal_stats|'
                  r'signal_kelly_trades_intraday|signal_kelly_backtest_intraday|'
                  r'signals_today)\.json$', pathname):
        return 0
    if _re.search(r'^/data/(?:boot|notifications|summary|summary_history|schedule_stats|alert)\.json$',
                  pathname) or pathname == '/data/feed.xml':
        return 60
    if _re.search(r'-(?:1m|3m|6m|1y)\.json$', pathname):
        return 60
    if _re.search(r'^/data/(?:futures|ad_line|new_high_low|position|rotation|volume_ratio|'
                  r'ma_alignment|signal_freq|etf_national_team_holders|etf_national_team_quarterly|'
                  r'global-extras-all)\.json$', pathname):
        return 60
    if _re.search(r'^/data/(?:signal_stats|futures_acc_trend|futures_acc_conclusion|'
                  r'fund_score_top|trade_sim_indices)\.json$', pathname):
        return 600
    return 3600


def cmd_purge_low_freq():
    """deploy 末尾统一 purge 低频文件(决策清单项5, 2026-08-18)。

    扫描 static-site/data/ 下所有 .json, 筛出落在 LOW_FREQ(3600s) 档的文件,
    调 purge_cache(prefix="/") 清 CF edge cache, 消除低频文件最长 4h 旧版残留窗口。
    高频/关键(ttl=0/60s)/MED(600s) 文件不 purge(不缓存或很快过期)。
    purge_cache 内部已对「部分批失败」「PURGE_SECRET 未设」notify 告警(项8);
    命令自身异常(如 HTTP 连接问题)由 deploy.sh 侧 run_r2_upload 失败分支 notify 兜底。
    """
    data_dir = STATIC_DIR / "data"
    keys = []
    for f in sorted(data_dir.glob("*.json")):
        pathname = f"/data/{f.name}"
        if _data_cache_ttl(pathname) == 3600 and f.exists():
            keys.append(f"data/{f.name}")
    # 保留全局上传锁：data-large 的非 overfit 文件仅自动清 /r2/，/data/ 低频路径
    # 依赖本次收尾。若并行早清，读者可能在 PUT 前重缓存旧对象，之后无对应清理。
    import uuid
    from util_atomic import atomic_write_json
    cache_keys = ["/" + k for k in keys]
    result = {
        "schema_version": 1,
        "run_id": os.environ.get("R2_PURGE_RUN_ID") or uuid.uuid4().hex,
        "request_sha256": hashlib.sha256(
            json.dumps(cache_keys, separators=(",", ":")).encode()).hexdigest(),
        "requested_keys": cache_keys,
        "failed_keys": cache_keys,
        "status": "pending",
    }
    result_path = os.environ.get("R2_PURGE_RESULT_PATH")
    print("PURGE_REQUEST: " + json.dumps(result, ensure_ascii=False), flush=True)
    if result_path:
        atomic_write_json(result_path, result, mode=0o600)
    print(f"→ 低频文件统一 purge: {len(keys)} 个(决策清单项5, 消除 4h 旧版残留)")
    failed = []
    success = purge_cache(keys, failed_keys=failed)
    result.update(status="complete" if success else "failed", failed_keys=failed)
    if result_path:
        atomic_write_json(result_path, result, mode=0o600)
    print("PURGE_RESULT: " + json.dumps(result, ensure_ascii=False), flush=True)
    return success


def _list_keys(prefix, bucket=None):
    """list bucket 下 prefix 的对象 key 列表（list-type=2），带 continuation-token 分页取全量。

    #126(2026-09-30): 单页上限 1000, 原实现只取第一页——large-json/(31663 对象)等超量前缀
    枚举漏对象, prune 单页即漏。改循环续页直到 NoMoreContents; token 取 XML NextContinuationToken,
    请求参数原样经 s3_request 的 SigV4 排序(#126 SigV4 修复配套)。"""
    import re
    bkt = bucket or BUCKET
    out = []
    token = ""
    while True:
        q = f"list-type=2&prefix={quote(prefix, safe='')}"
        if token:
            q += f"&continuation-token={quote(token, safe='')}"
        status, data = s3_request("GET", "", query=q, bucket=bkt)
        if status != 200:
            print(f"⚠ list prefix={prefix} bucket={bkt} 失败 status={status} {data[:200]}")
            return out
        text = data.decode("utf-8", errors="replace")
        out.extend(re.findall(r"<Key>([^<]+)</Key>", text))
        if "<IsTruncated>true</IsTruncated>" not in text:
            break
        m = re.search(r"<NextContinuationToken>([^<]+)</NextContinuationToken>", text)
        if not m:
            break
        token = m.group(1)
    return out


def _latest_dated_key(prefix, name, bucket=None):
    """查 prefix/<name>_ 下最新带日期的 key,返回 (date_str, key) 或 None。
    用于周/月备份的"本周/本月首次"判断:对比最新 key 的日期与今天。"""
    import re
    bkt = bucket or BACKUP_BUCKET
    keys = _list_keys(f"{prefix}{name}_", bucket=bkt)
    dated = []
    for k in keys:
        m = re.search(r"(\d{8})\.db(?:\.gz)?$", k)
        if m:
            dated.append((m.group(1), k))
    if not dated:
        return None
    dated.sort(reverse=True)  # 日期降序,取最新
    return dated[0]


def _maybe_upload_weekly(name, payload, today_str, bucket=None):
    """若本周(ISO 周)尚未上传周备份,则上传一份(payload 复用日备份压缩内容)。

    判断:查 weekly/<name>_ 最新 key 日期,若与今天不在同一 ISO 年+周则上传。
    用 ISO week 而非自然周一,节假日跳过自动顺延到本周首个交易日上传。
    周备份 = 当日日备份的副本(同 gz 内容,不同 prefix),不额外压缩。"""
    import datetime as _dt
    bkt = bucket or BACKUP_BUCKET
    today = _dt.datetime.strptime(today_str, "%Y%m%d").date()
    today_iso = today.isocalendar()  # (ISO year, ISO week, ISO weekday)
    latest = _latest_dated_key("weekly/", name, bucket=bkt)
    if latest is not None:
        latest_date = _dt.datetime.strptime(latest[0], "%Y%m%d").date()
        latest_iso = latest_date.isocalendar()
        if latest_iso[:2] == today_iso[:2]:  # 同 ISO 年 + 周
            print(f"  周备份: 本周已有 {latest[1]}, 跳过")
            return False
    key = f"weekly/{name}_{today_str}.db.gz"
    status, data = s3_request("PUT", key, payload, bucket=bkt)
    if status == 200:
        print(f"  ✓ 周备份副本 -> {bkt}/{key} (本周首次)")
        return True
    print(f"  ⚠ 周备份上传失败 status={status} {data.decode('utf-8', errors='replace')[:200]}")
    return False


def _maybe_upload_monthly(name, payload, today_str, bucket=None):
    """若本月尚未上传月备份,则上传一份(payload 复用日备份压缩内容)。

    判断:查 monthly/<name>_ 最新 key 日期,若与今天不在同一年+月则上传。
    月备份 = 当日日备份的副本,保留期由 _prune_r2_backup 的 monthly_days 参数管
    (2026-12-17 #395 起生产口径: 小库 30 天/public_fund 30 天),防长期损坏/误删。"""
    import datetime as _dt
    bkt = bucket or BACKUP_BUCKET
    today = _dt.datetime.strptime(today_str, "%Y%m%d").date()
    latest = _latest_dated_key("monthly/", name, bucket=bkt)
    if latest is not None:
        latest_date = _dt.datetime.strptime(latest[0], "%Y%m%d").date()
        if latest_date.year == today.year and latest_date.month == today.month:
            print(f"  月备份: 本月已有 {latest[1]}, 跳过")
            return False
    key = f"monthly/{name}_{today_str}.db.gz"
    status, data = s3_request("PUT", key, payload, bucket=bkt)
    if status == 200:
        print(f"  ✓ 月备份副本 -> {bkt}/{key} (本月首次)")
        return True
    print(f"  ⚠ 月备份上传失败 status={status} {data.decode('utf-8', errors='replace')[:200]}")
    return False


def _maybe_upload_weekly_file(name, path, today_str, bucket=None):
    """同 _maybe_upload_weekly, 但分片流式上传本地 .gz 文件(大库用, 不整文件进内存)。

    [2026-10-27] 周副本改**同桶服务端复制**(S3 CopyObject: PUT + x-amz-copy-source):
      源 = 当日日备份 key `backup/<name>_<today>.db.gz`(调用方刚上传完), 目标 = `weekly/...`,
      两者**同桶同账号**(均由 _route_bucket 按 BACKUP_BUCKET=signal-backup2 选同一套端点/凭据)。
      动机: 原实现把同一个 790MB .gz 再跨境 PUT 一遍, 白占全局上传锁 ~28 分钟(实测跨境 500-580KB/s)。
    **失败一律回退原 PUT 上传路径**(异常 / 非 200 / 200 但响应体不带 <CopyObjectResult): 备份是最后一道保险,
      宁可多走一次跨境, 也不能因复制失败丢备份。回退路径与改动前逐字一致(_upload_file_to_key)。
    ⚠ 维护耦合: 复制路径隐含假设「源 = 同桶内 `backup/<name>_<today>.db.gz`」。若日后日常备份改桶或改前缀,
      复制会恒 404 并静默回退 PUT(安全, 但白跑一次跨境), 届时须同步改此处的 src_key。
    """
    import datetime as _dt
    bkt = bucket or BACKUP_BUCKET
    today = _dt.datetime.strptime(today_str, "%Y%m%d").date()
    latest = _latest_dated_key("weekly/", name, bucket=bkt)
    if latest is not None:
        latest_date = _dt.datetime.strptime(latest[0], "%Y%m%d").date()
        if latest_date.isocalendar()[:2] == today.isocalendar()[:2]:  # 同 ISO 年 + 周
            print(f"  周备份: 本周已有 {latest[1]}, 跳过")
            return False
    key = f"weekly/{name}_{today_str}.db.gz"
    src_key = f"backup/{name}_{today_str}.db.gz"
    copy_err = ""
    try:
        # R2 要求 copy-source 带前导 `/`(官方 changelog); key 按 SigV4 规范 URL 编码(保留 `/`)。
        status, data = s3_request(
            "PUT", key, bucket=bkt, content_type="application/gzip",
            extra_headers={"x-amz-copy-source": f"/{bkt}/{quote(src_key, safe='/')}"},
        )
        # 正向断言: CopyObject 成功体必含 <CopyObjectResult(可带 xmlns 属性, 不影响子串匹配)。
        # 反向补充: 复制在响应流开始后才失败时仍返回 200 + <Error> 体 ⇒ 不能只看状态码;
        #           而 200 + 空体/非 XML 体(对象其实没建)也不得判成功 ⇒ 必须正向命中才算成功。
        if status == 200 and b"<CopyObjectResult" in data and b"<Error>" not in data:
            print(f"  ✓ 周备份副本(同桶服务端复制) -> {bkt}/{key} (本周首次)")
            return True
        copy_err = f"status={status} {data.decode('utf-8', errors='replace')[:200]}"
    except Exception as e:  # noqa: BLE001 — 任何异常(权限/限流/网络/超时)都回退, 备份不可丢
        copy_err = f"{type(e).__name__}: {e}"
    print(f"  ⚠ 周备份服务端复制失败({copy_err}), 回退 PUT 上传 -> {bkt}/{key}")
    status, data = _upload_file_to_key(key, path, "application/gzip", bucket=bkt)
    if status == 200:
        print(f"  ✓ 周备份副本 -> {bkt}/{key} (本周首次)")
        return True
    print(f"  ⚠ 周备份上传失败 status={status} {data.decode('utf-8', errors='replace')[:200]}")
    return False


def _maybe_upload_monthly_file(name, path, today_str, bucket=None):
    """同 _maybe_upload_monthly, 但分片流式上传本地 .gz 文件(大库用, 不整文件进内存)。

    [2026-10-27] 月副本同周副本一样改**同桶服务端复制**(S3 CopyObject: PUT + x-amz-copy-source):
      源 = 当日日备份 key `backup/<name>_<today>.db.gz`(调用方刚上传完), 目标 = `monthly/...`,
      两者**同桶同账号**(均由 _route_bucket 按 BACKUP_BUCKET=signal-backup2 选同一套端点/凭据)。
      动机同周副本: 原实现把同一个 790MB .gz 再跨境 PUT 一遍(每月一次, 白占全局上传锁 ~28 分钟)。
    **失败一律回退原 PUT 上传路径**(异常 / 非 200 / 200 但响应体不带 <CopyObjectResult): 备份是最后一道保险,
      宁可多走一次跨境, 也不能因复制失败丢备份。回退路径与改动前逐字一致(_upload_file_to_key)。
    ⚠ 维护耦合: 复制路径隐含假设「源 = 同桶内 `backup/<name>_<today>.db.gz`」。若日后日常备份改桶或改前缀,
      复制会恒 404 并静默回退 PUT(安全, 但白跑一次跨境), 届时须同步改此处的 src_key。
    """
    import datetime as _dt
    bkt = bucket or BACKUP_BUCKET
    today = _dt.datetime.strptime(today_str, "%Y%m%d").date()
    latest = _latest_dated_key("monthly/", name, bucket=bkt)
    if latest is not None:
        latest_date = _dt.datetime.strptime(latest[0], "%Y%m%d").date()
        if latest_date.year == today.year and latest_date.month == today.month:
            print(f"  月备份: 本月已有 {latest[1]}, 跳过")
            return False
    key = f"monthly/{name}_{today_str}.db.gz"
    src_key = f"backup/{name}_{today_str}.db.gz"
    copy_err = ""
    try:
        # R2 要求 copy-source 带前导 `/`(官方 changelog); key 按 SigV4 规范 URL 编码(保留 `/`)。
        status, data = s3_request(
            "PUT", key, bucket=bkt, content_type="application/gzip",
            extra_headers={"x-amz-copy-source": f"/{bkt}/{quote(src_key, safe='/')}"},
        )
        # 正向断言: CopyObject 成功体必含 <CopyObjectResult(可带 xmlns 属性, 不影响子串匹配)。
        # 反向补充: 复制在响应流开始后才失败时仍返回 200 + <Error> 体 ⇒ 不能只看状态码;
        #           而 200 + 空体/非 XML 体(对象其实没建)也不得判成功 ⇒ 必须正向命中才算成功。
        if status == 200 and b"<CopyObjectResult" in data and b"<Error>" not in data:
            print(f"  ✓ 月备份副本(同桶服务端复制) -> {bkt}/{key} (本月首次)")
            return True
        copy_err = f"status={status} {data.decode('utf-8', errors='replace')[:200]}"
    except Exception as e:  # noqa: BLE001 — 任何异常(权限/限流/网络/超时)都回退, 备份不可丢
        copy_err = f"{type(e).__name__}: {e}"
    print(f"  ⚠ 月备份服务端复制失败({copy_err}), 回退 PUT 上传 -> {bkt}/{key}")
    status, data = _upload_file_to_key(key, path, "application/gzip", bucket=bkt)
    if status == 200:
        print(f"  ✓ 月备份副本 -> {bkt}/{key} (本月首次)")
        return True
    print(f"  ⚠ 月备份上传失败 status={status} {data.decode('utf-8', errors='replace')[:200]}")
    return False


def _prune_layer(prefix, keep_days, bucket=None, per_name_days=None, now=None):
    """删 prefix 下日期 >keep_days 的 key(从 key 名解析 YYYYMMDD)。

    泛化版清理:backup/ weekly/ monthly/ 三层共用此函数。
    正则兼容 .db(旧)与 .db.gz(新,压缩上传后),避免旧 .db 残留堆积。
    per_name_days(2026-10-25): {name: days} 按备份对象覆盖保留天数(public_fund 大库单独
      缩短, 不改变 sentiment/etf_national_team 的既有天数)。
    安全守卫(2026-12-09, reviewer B2): 每个 <name> 至少保留日期最大的一份, 即使它已超
      keep_days。三个真实场景会出现「唯一一份超期 key」而 prune 仍无条件跑: ①非交易日/
      源库 size+mtime 未变时 _backup_public_fund_db 跳过上传不产新 key(keep=1 会把唯一
      日 key 删成 0 份, 备份链断档); ②上传失败夜同样; ③链路开头取 today、prune 拖过午夜
      会误删刚传的当日 key。守卫只多保 1 份(正常有更新 key 时超期旧 key 照删), 稳态容量
      不增加; 不影响 per_name_days 语义(窗口判定不变, 守卫只在其后兜底)。state 类
      *.tar.gz 等不匹配日期正则的 key 维持既有跳过(不删也不参与守卫)。
    #393(2026-12-17, F2 返修): ①两阶段化(先算待删集 → 底线对账+单轮上限 → 再删, 约束5,
      见 _prune_safety_check; 底线=守卫 key 回归断言+当日 key, 独立构造非 stale 补集);
      ②删除失败收尾统一告警(约束3, 原来只 print ⚠ 静默);
      ③now 参数供测试冻结运行日注入(L51), 缺省 = 当前时刻。"""
    import re, datetime as _dt
    bkt = bucket or BACKUP_BUCKET
    keys = _list_keys(prefix, bucket=bkt)
    now = now or _dt.datetime.now()
    # <name>_<YYYYMMDD>.db(.gz): name 允许含下划线(etf_national_team), 贪婪回溯到
    # 末尾「_<8 位日期>.db.gz」; date 段 YYYYMMDD 字典序=时间序, 直接比字符串。
    _rx = re.compile(r"^(?P<name>.+)_(?P<ds>\d{8})\.db(?:\.gz)?$")
    latest = {}
    for key in keys:
        g = _rx.match(key)
        if not g:
            continue
        nm, ds = g.group("name"), g.group("ds")
        if nm not in latest or ds > latest[nm][0]:
            latest[nm] = (ds, key)
    stale = []
    for key in keys:
        g = _rx.match(key)
        if not g:
            continue
        nm, ds = g.group("name"), g.group("ds")
        try:
            kd = _dt.datetime.strptime(ds, "%Y%m%d")
        except ValueError:
            continue
        keep = keep_days
        if per_name_days:
            for pn, days in per_name_days.items():
                if key.startswith(f"{prefix}{pn}_"):
                    keep = days
                    break
        if kd < now - _dt.timedelta(days=keep):
            if latest.get(nm, ("", ""))[0] == ds:
                print(f"  守卫保留 {bkt}/{key}(超 {keep} 天, 但为 {nm} 最新一份, "
                      f"防非交易日/上传失败夜删成 0 份)")
                continue
            stale.append(key)
    if not stale:
        return 0
    # #393 约束5(F2 返修: 底线集独立构造, 不用 stale 补集): ①每 name 最新守卫 key(回归断言,
    # 守卫判定逻辑被未来改动破坏时在此拦截)+②当日日期 key(窗口参数配 0/负时兜底拦截)。
    today_ds = now.strftime("%Y%m%d")
    keep_keys = {tup[1] for tup in latest.values()}
    keep_keys |= {k for k in keys if _rx.match(k) and _rx.match(k).group("ds") == today_ds}
    ok, reason = _prune_safety_check(bkt, prefix, stale, keep_keys)
    if not ok:
        print(f"  ⚠ {prefix} prune 安全检查不过({reason}), 本轮中止删除")
        return 0
    deleted = 0
    failed = []
    for key in stale:
        st, _ = s3_request("DELETE", key, bucket=bkt, keep_alive=True)
        if st == 204:
            deleted += 1
            print(f"  删除旧 {bkt}/{key}")
        else:
            failed.append(key)
            print(f"  ⚠ 删除失败 {bkt}/{key} status={st}")
    if failed:  # #393 约束3: 删除失败告警不静默(幂等留待下轮, 但必须有人知晓)
        _notify_prune_alert(bkt, prefix, "delete-failed",
                            f"{len(failed)}/{len(stale)} 个过期 key 删除失败", sample=failed)
    return deleted


def _prune_r2_backup(keep_days=14, weekly_days=28, monthly_days=365, bucket=None, per_name_days=None):
    """分层清理 R2 备份(日/周/月三层独立清理, 三层天数均可配置):
      - backup/  日备份: keep_days
      - weekly/  周备份: weekly_days
      - monthly/ 月备份: monthly_days

    函数缺省值保持旧口径(14/28/365)兼容既有调用/测试; 生产口径由调用方 cmd_upload_db
    传入: 小库 4/7/30(月备 2026-12-17 #395 由 90 缩短) + public_fund 按
    _PUBLIC_FUND_RETENTION_DAYS 覆盖(2026-12-07 用户拍板收紧, R2 备份桶 51GB 压到稳态 ≈9GB,
    /tmp/r2-backup-bucket-audit-20261207.md)。
    #393(2026-12-17): 保留期常量集中至顶部参数区(R2_BACKUP_KEEP_DAYS 等, 单一事实源);
    层内删除防护/失败告警见 _prune_layer docstring(#393 约束3/5)。
    三层独立清理,防窗口外及长期的损坏/误删。
    R2 桶 lifecycle 规则曾注释称配了同样天数(双保险:代码清理 + R2 自动过期),
    但 GetBucketLifecycleConfiguration 实测 403(凭证无权限)未验证——实际清理
    以本代码为准,lifecycle 是否在位需 CF 控制台或更高权限 token 确认。
    历史 key 为 backup/<name>_YYYYMMDD.db,2026-07-15 起改压缩上传
    backup/<name>_YYYYMMDD.db.gz;weekly/monthly 自 2026-07 起新增,均为 .db.gz。
    per_name_days: {prefix: {name: days}} 按对象覆盖保留天数(大库 public_fund 专用,
      不传 = 全部沿用三层参数)。"""
    bkt = bucket or BACKUP_BUCKET
    per = per_name_days or {}
    total = 0
    total += _prune_layer("backup/", keep_days, bucket=bkt, per_name_days=per.get("backup/"))
    total += _prune_layer("weekly/", weekly_days, bucket=bkt, per_name_days=per.get("weekly/"))
    total += _prune_layer("monthly/", monthly_days, bucket=bkt, per_name_days=per.get("monthly/"))
    if total:
        print(f"{bkt} 分层清理共 {total} 个旧备份"
              f" (backup/ {keep_days}天 + weekly/ {weekly_days}天 + monthly/ {monthly_days}天"
              f"{', 大库按 per_name_days 覆盖' if per else ''})")


# ---- protected-versions nav_bucket 旧版客户端清理(2026-12-07, R2 备份桶压容量) ----
# 审计(/tmp/r2-backup-bucket-audit-20261207.md): 新桶 signal-backup2 51.01GB, 主因
# protected-versions 18.0GiB —— 99.7% 是 nav_bucket 逐日旧版快照(r2_safe_write.py 覆盖前
# 备份写入 `protected-versions/v1/<BUCKET>/<key>/<sha>`, 无 prune/无 lifecycle)。
# 用户 2026-12-07 拍板稳态 ≈9GB: nav_bucket 保留 1 天 + 每 key 最新一版。
# 为什么可删: 恢复主路径 = 本地 journal+payloads(r2_safe_write recover); nav_bucket 又可由
# public_fund.db + scripts/export_fund_nav.py 全量再生成 ⇒ 旧版快照只留三类(最新一版/窗口内/
# journal 引用), 其余客户端删除。**只碰 nav_bucket 前缀**, overfit pair/CRITICAL 的
# protected-versions 同桶共存, 前缀白名单硬校验绝不触碰。
_PROTECTED_NAV_PREFIX = f"protected-versions/v1/{BUCKET}/nav_bucket/"
_PROTECTED_NAV_PRUNE_WINDOW_DAYS = 1  # nav_bucket 旧版保留窗口(天, UTC, 用户拍板 1 天)
# 版本 key 严格形态: protected-versions/v1/<bucket>/nav_bucket/<xx>.json/<sha256 64hex>
_RE_PROTECTED_NAV_VERSION = re.compile(
    r"^protected-versions/v1/[a-z0-9-]+/nav_bucket/[^/]+\.json/[a-f0-9]{64}$")

# overfit 监控两键的逐日旧版快照(2026-12-07 R2 压容量第二批, 用户拍板):
# 自 2026-11-11 起逐日累积无裁剪(实测 ext 19 版 0.362GB + plain 20 版 0.120GB, 日增约 25MB,
# 约 1 个月把备份桶推回 10GB 以上)。保留规则与 nav 完全一致: 每原始 key 最新一版 + 窗口内
# (默认 1 天, UTC)+ journal 引用, 其余客户端删除; 前缀各自白名单硬校验绝不互删。
_PROTECTED_DATA_PRUNE_WINDOW_DAYS = 1  # overfit 两键旧版保留窗口(天, UTC, 同 nav 拍板 1 天)
# (日志名, 前缀, 严格正则) —— 前缀用 BUCKET 常量拼, 不硬编码桶名; 正则严格匹配
# protected-versions/v1/<bucket>/data/<key>/<sha256 64hex>, 不匹配本目标形态的一律保留。
_PROTECTED_OVERFIT_TARGETS = (
    ("overfit_monitor_ext.json",
     f"protected-versions/v1/{BUCKET}/data/overfit_monitor_ext.json/",
     re.compile(r"^protected-versions/v1/[a-z0-9-]+/data/overfit_monitor_ext\.json/[a-f0-9]{64}$")),
    ("overfit_monitor.json",
     f"protected-versions/v1/{BUCKET}/data/overfit_monitor.json/",
     re.compile(r"^protected-versions/v1/[a-z0-9-]+/data/overfit_monitor\.json/[a-f0-9]{64}$")),
)


def _parse_s3_datetime(text):
    """解析 S3 ListObjectsV2 的 LastModified(ISO8601 Z 结尾, 秒/毫秒两种形态)为 aware UTC。"""
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.datetime.strptime(text, fmt).replace(
                tzinfo=datetime.timezone.utc)
        except ValueError:
            continue
    return None


def _list_objects(prefix, bucket=None):
    """list bucket 下 prefix 的对象(key/size/last_modified, list-type=2), 分页取全量。

    通用带 size/mtime 的枚举器(2026-12-07, prune-protected-versions 用): _list_keys 只回
    key 列表, 删除判定需要 LastModified(最新一版/窗口判定)与 Size(将删/已删字节可观测)。
    返回 [{"key": str, "size": int, "last_modified": aware-UTC datetime|None}]; 单条目缺字段/
    日期解析失败跳过该条(不整页丢弃); 请求失败返回已取部分并打警告(沿用 _list_keys 口径)。
    与 _list_keys 同走 s3_request(SigV4 复用, 不做第二套签名实现)。
    """
    import xml.etree.ElementTree as ET
    bkt = bucket or BUCKET
    out = []
    token = ""
    while True:
        q = f"list-type=2&prefix={quote(prefix, safe='')}"
        if token:
            q += f"&continuation-token={quote(token, safe='')}"
        status, data = s3_request("GET", "", query=q, bucket=bkt)
        if status != 200:
            print(f"⚠ list objects prefix={prefix} bucket={bkt} 失败 status={status} "
                  f"{data[:200] if isinstance(data, (bytes, bytearray)) else data}")
            return out
        try:
            root = ET.fromstring(data)
        except ET.ParseError:
            print(f"⚠ list objects prefix={prefix} bucket={bkt} XML 解析失败")
            return out
        for el in root.iter():
            tag = el.tag.rsplit("}", 1)[-1]  # 兼容带/不带 namespace
            if tag != "Contents":
                continue
            obj = {}
            for child in el:
                name = child.tag.rsplit("}", 1)[-1]
                if name in ("Key", "Size", "LastModified"):
                    # 原始键用 XML 标签名小写(key/size/lastmodified), 下统一转 last_modified
                    obj[name.lower()] = (child.text or "").strip()
            if not obj.get("key"):
                continue
            try:
                obj["size"] = int(obj.get("size") or 0)
            except (TypeError, ValueError):
                obj["size"] = 0
            obj["last_modified"] = _parse_s3_datetime(obj.pop("lastmodified", "") or "")
            out.append(obj)
        if root.tag.rsplit("}", 1)[-1] == "Error" or any(
                c.tag.rsplit("}", 1)[-1] == "Error" for c in root):
            print(f"⚠ list objects prefix={prefix} bucket={bkt} 返回 Error 体")
            return out
        text = data.decode("utf-8", errors="replace")
        if "<IsTruncated>true</IsTruncated>" not in text:
            break
        import re as _re
        m = _re.search(r"<NextContinuationToken>([^<]+)</NextContinuationToken>", text)
        if not m:
            break
        token = m.group(1)
    return out


def _protected_journal_backup_keys(root=None):
    """收集本地 protected journal(SafeWriter root) 里所有 backup_key 引用, 返回 (keys, unreadable)。

    root=None 用 SafeWriter 同款派生: STATIC_DIR.parent/data/.r2-protected
    (= r2_safe_write.SafeWriter.root, 由 api['STATIC_DIR'] 派生; REPO env 已在模块加载时
    决定 STATIC_DIR, 与 SafeWriter 实例同源)。
    只读 root/*.json(排除 gc-manifest.json)与 history/*.json 的 backup_key 字段;
    单文件读/解析失败跳过并计入 unreadable(不抛)—— prune 侧把「journal 读不了」按
    「无引用」处理并保留其它两类保留集, unreadable 计数随日志带出供监控。
    """
    base = Path(root) if root is not None else (STATIC_DIR.parent / "data" / ".r2-protected")
    keys = set()
    unreadable = 0
    candidates = []
    if base.is_dir():
        candidates.extend(sorted(p for p in base.glob("*.json") if p.name != "gc-manifest.json"))
        hist = base / "history"
        if hist.is_dir():
            candidates.extend(sorted(hist.glob("*.json")))
    for path in candidates:
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            unreadable += 1
            continue
        if isinstance(row, dict):
            bk = row.get("backup_key")
            if isinstance(bk, str) and bk:
                keys.add(bk)
    return keys, unreadable


def _delete_objects_batch(keys, bucket=None):
    """S3 DeleteObjects 批量删除(POST ?delete=, ≤1000/批, Content-MD5 必带)。

    复用 s3_request(SigV4/重试/路由零第二实现)。返回 (requested, deleted, errors):
    requested=送删 key 数; deleted=响应 <Deleted> 计数; errors=响应 <Error> 列表
    [{key, code, message}](S3 批删按对象逐条返回结果, 单条失败不炸整个请求)。
    请求级失败(非 200/异常)直接 raise 给调用方 loud 处理, 不静默吞。
    """
    import base64
    from xml.sax.saxutils import escape
    bkt = bucket or BUCKET
    requested = deleted = 0
    errors = []
    for i in range(0, len(keys), 1000):
        chunk = keys[i:i + 1000]
        body = ("<Delete>" + "".join(
            f"<Object><Key>{escape(k)}</Key></Object>" for k in chunk) + "</Delete>").encode("utf-8")
        # S3 DeleteObjects 协议要求 Content-MD5(未带直接 400 InvalidRequest)。
        md5_b64 = base64.b64encode(hashlib.md5(body).digest()).decode("ascii")
        status, data = s3_request("POST", "", payload=body, query="delete=", bucket=bkt,
                                  content_type="application/xml",
                                  extra_headers={"content-md5": md5_b64})
        if status != 200:
            raise RuntimeError(
                f"DeleteObjects 失败 status={status} batch={i // 1000 + 1} "
                f"{data[:200] if isinstance(data, (bytes, bytearray)) else data}")
        import xml.etree.ElementTree as ET
        root = ET.fromstring(data)
        for el in root.iter():
            tag = el.tag.rsplit("}", 1)[-1]
            if tag == "Deleted":
                deleted += 1
            elif tag == "Error":
                entry = {}
                for child in el:
                    name = child.tag.rsplit("}", 1)[-1].lower()
                    if name in ("key", "code", "message"):
                        entry[name] = (child.text or "").strip()
                errors.append(entry)
        requested += len(chunk)
    return requested, deleted, errors


def _prune_protected_prefix(prefix, version_re, window_days, apply=False, expect=None,
                            now=None, log_tag="protected-nav-prune",
                            what="nav_bucket 旧版快照"):
    """清理 BACKUP_BUCKET 的 protected-versions 逐日旧版快照 —— 通用单前缀实现
    (2026-12-07 第二批起从 nav 专用抽成可传 (prefix, regex, window); nav 语义逐字不变)。

    保留集(满足其一即留, 多条命中按 latest > in_window > journal 记因):
      ① 每个原始 key(=key 去掉 sha 段)按 LastModified 的最新一版(超窗也保留);
      ② LastModified 在窗口内的版本(调用方定窗口, 默认口径 1 天 UTC);
      ③ 本地 journal 引用的 backup_key(root/*.json + history/*.json, 不可读按无引用处理)。
    安全四闸:
      - 默认 dry-run(apply=False 只打印将删清单); cmd 侧 --yes 才真删;
      - expect 计数闸门: 待删数量 != N ⇒ 整轮 abort 零删除(Raise, 防列举漂移误删);
      - 前缀白名单硬校验: 列举结果按 version_re 分流, 任何不匹配的 key
        (其它前缀/形态异常)一律保留**绝不进删除集**, 删除集再二次断言全匹配;
      - 批量 DeleteObjects(≤1000/批, Content-MD5); 删后同一列举器复查, 剩余 != 保留集
        ⇒ raise(cmd 侧 exit 非 0, loud 不静默)。
    失败路径全部 loud(异常上抛); 自动链路调用方须 try/except 包住(见
    cmd_upload_fund_nav / cmd_upload_db 尾部, 只打 R2_PROTECTED_*_PRUNE 警告不改主 rc)。
    返回 {"listed", "unrecognized_kept", "keep": {...}, "delete_count", "delete_bytes",
           "deleted", "recheck_ok", ...}(dry-run 时 deleted=None)。
    """
    window = int(window_days)
    now = now or datetime.datetime.now(datetime.timezone.utc)
    listed = _list_objects(prefix, bucket=BACKUP_BUCKET)
    by_key = {obj["key"]: obj for obj in listed}
    recognized, unrecognized = [], []
    for obj in listed:
        (recognized if version_re.match(obj["key"]) else unrecognized).append(obj)
    # ① 每原始 key 最新一版(同刻并列取字典序最大, 判定确定性可测)
    latest = {}
    for obj in recognized:
        orig = obj["key"].rsplit("/", 1)[0]
        cur = latest.get(orig)
        if cur is None or (obj["last_modified"], obj["key"]) > (cur["last_modified"], cur["key"]):
            latest[orig] = obj
    # ② 窗口内; ③ journal 引用(不可读按无引用, unreadable 带出观测)
    journal_keys, journal_unreadable = _protected_journal_backup_keys()
    keep = {}
    for orig, obj in latest.items():
        keep[obj["key"]] = "latest"
    cutoff = now - datetime.timedelta(days=window)
    for obj in recognized:
        if obj["key"] not in keep and obj["last_modified"] is not None \
                and obj["last_modified"] >= cutoff:
            keep[obj["key"]] = "in_window"
    for jk in journal_keys:
        if jk in by_key and jk not in keep:
            keep[jk] = "journal"
    # 白名单硬校验: 删除集只从「严格匹配本目标形态」的对象里取 —— 形态异常/其它前缀的 key
    # (与 protected-versions 同桶的其它数据键/CRITICAL 快照等)一律保留, 绝不进删除集;
    # 下面二次断言防后续维护把非本目标 key 混进删除集。
    to_delete = [obj for obj in recognized if obj["key"] not in keep]
    bad = [o["key"] for o in to_delete if not version_re.match(o["key"])]
    if bad:
        raise RuntimeError(
            f"{log_tag} 白名单校验失败: 删除集出现非 {prefix} 前缀 key "
            f"({len(bad)} 个, 如 {bad[0]}), 整轮零删除")
    delete_bytes = sum(o["size"] for o in to_delete)
    keep_stat = {reason: sum(1 for r in keep.values() if r == reason)
                 for reason in ("latest", "in_window", "journal")}
    result = {
        "listed": len(listed), "unrecognized_kept": len(unrecognized),
        "keep": keep_stat, "journal_unreadable": journal_unreadable,
        "delete_count": len(to_delete), "delete_bytes": delete_bytes,
        "window_days": window, "apply": bool(apply),
    }
    mode = "APPLY" if apply else "DRY-RUN"
    print(f"[{log_tag}] {mode}: 列举 {len(listed)} 个({what}), "
          f"将删 {len(to_delete)} 个/{delete_bytes} B; 保留 latest {keep_stat['latest']} + "
          f"in_window {keep_stat['in_window']} + journal {keep_stat['journal']}"
          f" + 形态异常保底 {len(unrecognized)}; journal 不可读文件 {journal_unreadable} 个")
    if expect is not None and len(to_delete) != int(expect):
        raise RuntimeError(
            f"{log_tag} 计数闸门不符: 待删 {len(to_delete)} != --expect {expect}, 整轮零删除")
    if not to_delete:
        result.update(deleted=0, recheck_ok=True)
        print(f"[{log_tag}] 无待删对象, 零动作")
        return result
    if not apply:
        for obj in to_delete:
            print(f"[{log_tag}] 将删 {obj['key']} ({obj['size']} B, "
                  f"last_modified={obj['last_modified']})")
        result.update(deleted=0, recheck_ok=None)
        return result
    requested, deleted, errors = _delete_objects_batch(
        sorted(o["key"] for o in to_delete), bucket=BACKUP_BUCKET)
    if errors:
        raise RuntimeError(
            f"DeleteObjects 逐对象错误 {len(errors)} 个(不静默): "
            + "; ".join(f"{e.get('key')}:{e.get('code')}" for e in errors[:5]))
    # 删后同一列举器复查: 剩余必须 == 保留集(删掉的真没了 + 保留的一个不少)
    remaining = {o["key"] for o in _list_objects(prefix, bucket=BACKUP_BUCKET)}
    expect_remaining = set(by_key) - {o["key"] for o in to_delete}
    recheck_ok = remaining == expect_remaining
    result.update(deleted=deleted, recheck_ok=recheck_ok)
    print(f"[{log_tag}] 已删 {deleted}/{requested} 个/{delete_bytes} B; "
          f"复查剩余 {len(remaining)}(期望 {len(expect_remaining)}), "
          f"{'一致' if recheck_ok else '不一致'}")
    if not recheck_ok:
        extra = sorted(remaining - expect_remaining)[:5]
        missing = sorted(expect_remaining - remaining)[:5]
        raise RuntimeError(
            f"{log_tag} 删后复查不一致: 剩余 {len(remaining)} != 期望 "
            f"{len(expect_remaining)}(多出 {extra}, 缺少 {missing})")
    return result


def _prune_protected_nav_versions(apply=False, expect=None, window_days=None, now=None):
    """清理 protected-versions/v1/<BUCKET>/nav_bucket/ 逐日旧版快照(2026-12-07 用户拍板)。

    薄包装(2026-12-07 第二批起通用逻辑下沉 _prune_protected_prefix, 本函数行为/返回/日志
    与首版逐字等价, 现有调用/测试/CLI 不变):
    审计: protected-versions 18.0GiB 里 99.7% 是 nav_bucket 旧版, 无 prune 无 lifecycle;
    恢复主路径=本地 journal+payloads(r2_safe_write recover), nav_bucket 可由 DB +
    export_fund_nav.py 再生成 ⇒ 旧版只留三类(最新一版/窗口内/本地 journal 引用), 其余删。
    """
    return _prune_protected_prefix(
        _PROTECTED_NAV_PREFIX, _RE_PROTECTED_NAV_VERSION,
        _PROTECTED_NAV_PRUNE_WINDOW_DAYS if window_days is None else int(window_days),
        apply=apply, expect=expect, now=now,
        log_tag="protected-nav-prune", what="nav_bucket 旧版快照")


def _prune_protected_data_versions(apply=False, expect=None, window_days=None, now=None):
    """清理 protected-versions/v1/<BUCKET>/data/overfit_monitor{,_ext}.json/ 逐日旧版快照
    (2026-12-07 R2 压容量第二批, 用户拍板; 两个目标各自白名单硬校验, 绝不互删)。

    保留规则与 nav 完全一致(_prune_protected_prefix): 每原始 key 最新一版 + 窗口内
    (默认 1 天 UTC, _PROTECTED_DATA_PRUNE_WINDOW_DAYS)+ journal 引用。
    expect 语义 = **两个目标合计待删数**(先逐目标 dry-run 汇总对闸门, 不符整轮零删除,
    再逐目标 apply —— 与单前缀「list 一次对闸门再删」同语义, 多一次 dry-run 列举)。
    主流程(cmd_upload_db 尾部)用 apply=True 自动调用; 失败 loud 上抛, 由调用方
    try/except 包住只打 R2_PROTECTED_DATA_PRUNE 警告不改备份 rc。
    返回 [各目标 result](与 _prune_protected_prefix 同构, 顺序 = _PROTECTED_OVERFIT_TARGETS)。
    """
    window = _PROTECTED_DATA_PRUNE_WINDOW_DAYS if window_days is None else int(window_days)
    if expect is not None:
        planned = sum(
            _prune_protected_prefix(p, r, window, apply=False, now=now,
                                    log_tag=f"protected-data-prune:{name}",
                                    what=f"overfit_monitor 旧版快照({name})")["delete_count"]
            for name, p, r in _PROTECTED_OVERFIT_TARGETS)
        if planned != int(expect):
            raise RuntimeError(
                f"protected data prune 计数闸门不符: 合计待删 {planned} != --expect "
                f"{expect}, 整轮零删除")
    return [_prune_protected_prefix(
        p, r, window, apply=apply, now=now, log_tag=f"protected-data-prune:{name}",
        what=f"overfit_monitor 旧版快照({name})")
        for name, p, r in _PROTECTED_OVERFIT_TARGETS]


def cmd_prune_protected_versions():
    """prune-protected-versions [--yes] [--expect N] [--window-days N] [--scope nav|data|all]

    清理 signal-backup2 的 protected-versions 逐日旧版快照
    (2026-12-07 用户拍板 R2 压容量; 审计 /tmp/r2-backup-bucket-audit-20261207.md)。
    --scope: nav=nav_bucket 旧版(默认, 向后兼容); data=overfit_monitor/overfit_monitor_ext
    两键旧版; all=两者依次清(输出各 scope 一行汇总 listed/keep/delete_count/delete_bytes/recheck)。
    默认 dry-run 只打印将删清单; --yes 才真删; --expect N 计数闸门(该 scope 合计待删
    != N 整轮零删除)。**--expect 与 --scope all 互斥**(两 scope 合计计数歧义): 需带计数
    闸门时请分 scope 跑(先 --scope nav --expect N, 再 --scope data --expect M)。
    保留三类: 每原始 key 最新一版 / LastModified 在窗口内(默认 1 天) / 本地 journal 引用;
    只碰白名单前缀(各 scope 硬校验, 详见 _prune_protected_prefix)。
    退出码: 0=成功(dry-run/无待删同); 非 0=闸门/白名单/删除/删后复查任一失败(loud)。
    """
    import argparse
    ap = argparse.ArgumentParser(prog="prune-protected-versions")
    ap.add_argument("--yes", action="store_true", help="真删(默认 dry-run 只打印)")
    ap.add_argument("--expect", type=int, default=None,
                    help="计数闸门: 该 scope 合计待删数量必须等于 N, 否则整轮零删除并以非 0 退出")
    ap.add_argument("--window-days", type=int, default=None,
                    help="旧版保留窗口天数(默认 1, 用户 2026-12-07 拍板)")
    ap.add_argument("--scope", choices=("nav", "data", "all"), default="nav",
                    help="清理范围: nav=nav_bucket 旧版(默认, 向后兼容); data=overfit_monitor"
                         " 两键旧版; all=两者。与 --expect 互斥(需计数闸门时分 scope 跑)")
    args = ap.parse_args(sys.argv[2:])
    if args.expect is not None and args.scope == "all":
        sys.exit("--expect 与 --scope all 互斥(合计计数歧义): 请分 scope 跑"
                 "(先 --scope nav --expect N, 再 --scope data --expect M)")
    if args.scope in ("nav", "all"):
        _prune_protected_nav_versions(
            apply=args.yes, expect=args.expect if args.scope == "nav" else None,
            window_days=args.window_days)
    if args.scope in ("data", "all"):
        _prune_protected_data_versions(
            apply=args.yes, expect=args.expect if args.scope == "data" else None,
            window_days=args.window_days)


# ---- public_fund.db 大库备份(2026-10-25)----
# 为什么单独一条链路: 云上 public_fund.db 2.9G(2026-10-24 实测 2,921,410,560 B), 云主机
# RAM 仅 3G, 且库有 -wal/-shm 伴生文件(WAL 模式) ⇒ 不能像小库那样 read_bytes()+gzip 进内存,
# 也不能直接 cp 正在写的 .db 上传(主库与 -wal 不同步 = 可能拿到缺最新事务/打不开的损坏副本)。
# 处理: ①sqlite3 在线 backup API 生成一致快照(与 backup_db.sh 热备同方式, 不锁采集方读写)
#       ②4MiB 分块流式 gzip 到临时文件(内存恒定) ③分片流式 multipart 上传(每片现读现传)
#       ④成功/失败都删临时文件, 不留垃圾占生产盘(该盘只剩 6.6G)。
_DB_BACKUP_STATE_FILE = ".r2_db_backup_state.json"
# 保留期: 单份实测约 0.94GB(2026-12-09; 2026-10-25 首测 790,650,717 B = 0.75GB/份, 库随交易日增长)。
# 2026-10-25 首版缩短为 7/28/180; 2026-12-07 用户拍板再收紧为 2/7/30(R2 备份桶 51GB 压到
# 稳态 ≈9GB; 小库(sentiment/etf_national_team/stock_daily/sim_trade)同步收紧为 4/7/90,
# 由 cmd_upload_db 传参, 不在本 map 内); 2026-12-09 用户拍板日备再 2→1(目标 R2 稳态 ≤10GB
# 且多留余量, 大库 ≈ 0.94GB×(1+1+1) ≈ 2.8GB; 周备 7/月备 30 不变)。
# 2026-12-17 #395 用户拍板: 小库月备 90→30(满窗 3份→1份, 稳态上端 8.64GiB ≤9GiB 确定性达标)。
# _PUBLIC_FUND_RETENTION_DAYS 已移至顶部 #393 参数集中区(单一事实源; 值不变 1/7/30)。
_PFDB_STAGING_KEY = "backup_db/public_fund.db.gz"
# staging 生命周期(2026-12-07 R2 压容量, 用户拍板): ①上传中/失败/中止 = 保留(跨晚同一
# upload_id 续传的前提); ②日 key 已落地且 proof 复核通过后 = DELETE(它是同一内容的重复份,
# 常驻白占 0.94GB —— 审计 docs/ops/r2-backup-bucket-capacity-20261002.md:137); ③删除失败只
# 警告不判备份失败(残留=旧现状, 下一晚覆盖写, 续传身份为内容口径不受影响)。


def _load_db_backup_state(repo):
    """读「上次成功备份时的源文件 stat」台账(本地小 JSON), 用于跳过未变更的大库。"""
    try:
        return json.loads((repo / "data" / _DB_BACKUP_STATE_FILE).read_text())
    except (OSError, ValueError):
        return {}


def _save_db_backup_state(repo, state):
    """原子写台账(先写临时文件再 os.replace), 防半写 JSON 致下次读失败静默重传。"""
    p = repo / "data" / _DB_BACKUP_STATE_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
    os.replace(tmp, p)


# ---- 小库空间估算(2026-11-28 备份链 P0)----
# 11-22/23 失败根因: 旧公式 need = raw*2 + 64MiB + raw//100 把「gzip 输出」按 raw 同等大小预留,
# 且 gz 先落盘再读回内存, 磁盘峰值 = raw(快照) + raw(留出的 gz 余量)。实测 sentiment 82MB→24MB
# (29%), 该公式把 82MB 库判成需 ~230MB, 磁盘紧张时直接放弃。
# 新口径: ①gzip 直接在内存 BytesIO 里做(4MiB 分块, 内存峰值≈压缩后大小), 磁盘峰值只剩快照 raw
#         ②需求 = raw + 64MiB 余量(不再把 gz 体积记到磁盘)
#         ③确实连快照都放不下: 库≤512MiB → 走 SQLite serialize() 全内存路径(不落盘, 能传就传;
#           **有无来源证明都走**——有证明时 raw/tables/gzip 指纹全部从内存算, 见 MUST-2 返修)。
#           只有库超过内存上限才判「远端上传降级」, 本地热备(backup_db.sh 的 .db)已完成,
#           不把它说成「三库全失败」。
_SMALL_DB_SNAPSHOT_RESERVE = 64 << 20
_SMALL_DB_GZIP_PEAK_RATIO = 0.45        # 保守压缩比上限(实测 0.2-0.3; 旧文件写盘路径仍按它估峰值)
_SMALL_DB_INMEMORY_MAX = 512 << 20      # serialize 全内存路径上限(云上 RAM 3G, 防 OOM)


class InsufficientTempSpace(OSError):
    """临时空间不足(可归因于环境, 不是数据损坏)。调用方应记为「远端上传降级」。"""


def _small_db_space_need(raw_size):
    """小库流式路径峰值磁盘需求: 快照 raw + 64MiB 余量(gz 走内存, 不占盘)。"""
    return raw_size + _SMALL_DB_SNAPSHOT_RESERVE


def _fingerprint_bytes(data):
    return {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}


def _gzip_bytes(raw):
    """把 raw 字节分块 gzip 到内存(BytesIO), 返回 gz bytes。

    确定性(B2 返修,2026-11-29): gzip 头 MTIME 固定 0, 不取当前秒。public_fund 跨晚续传时
    服务端对象 = 旧夜已传分片 + 本夜补片; 只有「源库未变 ⇒ gz 逐字节相同」, 拼出的对象
    sha256 才与本夜 receipt 的 source["gzip"] 指纹一致(否则来源证明必报 fingerprint mismatch)。
    """
    import gzip
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=6, mtime=0) as fout:
        step = 4 * 1024 * 1024
        for off in range(0, len(raw), step):
            fout.write(raw[off:off + step])
    return buf.getvalue()


def _snapshot_gz_payload(src_path, source=None):
    """小库: 在线快照 + gzip 直接进内存, 返回 gz bytes(不落 gz 临时文件)。

    薄封装 `_sqlite_snapshot_to_gz(src, None, ...)` —— 保留既有测试/调用对
    `_sqlite_snapshot_to_gz` 的打桩点(单点失败注入仍覆盖生产路径)。
    """
    # 无来源证明时不传 source kwarg: 既有测试打桩函数只接受 (src, dst) 两个位置参数,
    # 保持该打桩面可用(单点失败注入仍覆盖生产路径)。
    if source is None:
        return _sqlite_snapshot_to_gz(src_path, None)
    return _sqlite_snapshot_to_gz(src_path, None, source=source)


def _sqlite_snapshot_to_gz(src_path, dst_gz_path=None, source=None):
    """用 SQLite 在线 backup API 取一致快照, 再分块 gzip 到 dst(全程不把整库读进内存)。

    WAL 说明: 库处于 WAL 模式时直接 cp 主文件会漏掉 -wal 里未 checkpoint 的事务, 且
    -wal/-shm 与主文件不同步 ⇒ 拉回的副本可能缺最新数据甚至打不开。backup API 在读事务里
    拷贝页面, 自动包含已提交的 WAL 内容, 产出的快照是自洽的单个 .db(不需要伴生文件)。
    实现细节: 快照先落临时目录(同盘, 需 ~源大小空间), gzip 完成即删快照。
    - dst_gz_path=None: gzip 写内存 BytesIO 返回 bytes(生产小库路径, 磁盘峰值只剩快照 raw)
    - dst_gz_path=路径: 写文件返回大小(public_fund 大库与既有调用)
    磁盘不够时(小库, dst_gz_path=None): 库≤512MiB → SQLite serialize() 全内存路径(不落盘);
    **有无来源证明都走**(2026-11-29 返修 MUST-2: 生产 backup_db 恒有 source proof, 旧条件
    `source is None` 使兜底永远打不到; 有证明时 raw/tables/gzip 指纹从内存直接算, 不读快照文件)。
    内存峰值(2026-11-29 返修 S4 按最坏路径复算, 假设: 单库串行、`sqlite3.Connection.serialize()`
    返回一份完整 DB 字节、BytesIO 扩容期新旧缓冲并存、getvalue() 再拷一份):
      ① serialize 阶段: 内存库页(≈raw) + serialize() 输出 bytes(raw) ≈ **2×raw**;
      ② mem 连接关闭后 gzip 阶段: raw + BytesIO 缓冲(最坏 ≈2×gz) + getvalue() 拷贝(gz)
         ≈ **raw + 3×gz**(buffer 与返回的 payload 在函数返回前同时存活)。
      合并最坏 = max(2×raw, raw+3×gz)。**不可压缩数据 gz≈raw ⇒ 约 4×raw**, 512MiB 上限下
      ≈ 2.0GiB(云上 3G 仅这次单库上传时占用, 与 4 并发分片读(≈256MiB)不同时发生);
      可压缩库(实测 DB 类 gz≈0.27×raw)≈1.8×raw ≈0.9GiB。当前三小库实际体积远低于 512MiB 上限;
      若未来逼近上限, 应先调小 `_SMALL_DB_INMEMORY_MAX`(reviewer S4 建议)。
      库超过上限才抛 InsufficientTempSpace 记「远端上传降级」。
    """
    import sqlite3, gzip, shutil, tempfile
    tmpdir = tempfile.mkdtemp(prefix="r2-db-snapshot-")
    snap = os.path.join(tmpdir, "snapshot.db")
    try:
        src = sqlite3.connect(Path(src_path).absolute().as_uri() + "?mode=ro", uri=True)
        raw_size = None
        if Path(src_path).name != "public_fund.db":
            # PRAGMA includes committed WAL pages, unlike src.stat().
            raw_size = src.execute("PRAGMA page_count").fetchone()[0] * src.execute("PRAGMA page_size").fetchone()[0]
            need = (_small_db_space_need(raw_size) if dst_gz_path is None else
                    raw_size + int(raw_size * _SMALL_DB_GZIP_PEAK_RATIO) + _SMALL_DB_SNAPSHOT_RESERVE)
            free = shutil.disk_usage(tmpdir).free
            if free < need:
                # MUST-2(2026-11-29): 生产 cmd_upload_db 在有 receipt 时**恒有 source proof**
                # (backup_db.sh 恒设 R2_DB_BACKUP_PROOF/RUN_ID) ⇒ 旧条件 `source is None` 永假,
                # 兜底是死代码。改为有无证明都走 serialize; 有证明时指纹全部从内存算。
                if dst_gz_path is None and raw_size <= _SMALL_DB_INMEMORY_MAX \
                        and hasattr(src, "serialize"):
                    print(f"  ↳ 临时空间 {free // 1024 // 1024}MB < 需求 {need // 1024 // 1024}MB, "
                          f"改走 SQLite serialize() 全内存快照(不落盘)")
                    mem = sqlite3.connect(":memory:")
                    try:
                        src.backup(mem)
                        raw = mem.serialize()
                        if source is not None:
                            from backup_source_proof import snapshot_counts_conn
                            source["raw"] = _fingerprint_bytes(raw)
                            source["tables"] = snapshot_counts_conn(mem, source["name"])
                    finally:
                        mem.close()
                        src.close()
                    payload = _gzip_bytes(raw)
                    if source is not None:
                        source["gzip"] = _fingerprint_bytes(payload)
                    return payload
                src.close()
                raise InsufficientTempSpace(
                    f"small DB snapshot: insufficient temporary space for raw snapshot "
                    f"(need {need} bytes, free {free} bytes)")
        dst = sqlite3.connect(snap)
        try:
            src.backup(dst)          # 在线热备: 不阻塞采集方读写, 拿到一致快照
        finally:
            dst.close()
            src.close()
        if source is not None:
            from backup_source_proof import fingerprint, snapshot_counts
            source["raw"] = fingerprint(snap)
            source["tables"] = snapshot_counts(snap, source["name"])
        if dst_gz_path is None:
            buf = io.BytesIO()
            with open(snap, "rb") as fin, gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=6,
                                                        mtime=0) as fout:
                shutil.copyfileobj(fin, fout, 4 * 1024 * 1024)   # 4MiB 分块, 内存峰值≈gz 体积
            payload = buf.getvalue()
            if source is not None:
                source["gzip"] = _fingerprint_bytes(payload)
            return payload
        # 确定性(B2 返修): 写文件路径同样固定 gzip 头 MTIME=0 —— public_fund 的 gz 每次备份
        # 重新生成, 续传拼装对象要与本夜指纹一致, 源库未变就必须逐字节相同。用 fileobj 而非
        # gzip.open(path) 是为了不把文件名写进 gzip 头(与 _gzip_bytes 输出格式一致)。
        with open(snap, "rb") as fin, open(dst_gz_path, "wb") as fraw, \
                gzip.GzipFile(filename="", fileobj=fraw, mode="wb", compresslevel=6, mtime=0) as fout:
            shutil.copyfileobj(fin, fout, 4 * 1024 * 1024)   # 4MiB 分块, 内存恒定
        if source is not None:
            from backup_source_proof import fingerprint
            source["gzip"] = fingerprint(dst_gz_path)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return os.path.getsize(dst_gz_path)


def _gzip_uncompressed_fingerprint(path):
    """解压 gz 文件一遍, 返回 (解压体 sha256, 解压体字节数)。

    G3/G4(2026-11-15): 备用机同步清单的 state 项契约要求 sha256_uncompressed/
    size_uncompressed(standby_sync.normalize_manifest 校验)。tar.gz 由本脚本就地生成,
    解压体指纹只是纯计算, 不触网、不改既有 receipt 字段语义(仅新增键)。
    """
    import gzip as _gzip
    h, size = hashlib.sha256(), 0
    with _gzip.open(path, "rb") as f:
        for part in iter(lambda: f.read(1 << 20), b""):
            h.update(part)
            size += len(part)
    return h.hexdigest(), size


def _verify_day_key_proof(key, source, bucket=None):
    """复制/直传后显式 HEAD 复核日 key 的 proof 元数据 + 长度(B2 返修, 2026-11-29)。

    multipart 用户元数据只在 CreateMultipartUpload 时定; 跨晚续传复用旧 upload_id 时不再
    Create, staging 对象元数据停在旧夜。日 key 若按默认 COPY 语义复制, 就会带旧夜
    run_id/digest ⇒ 来源证明 `restore_bound.head()` 逐项比 metadata(entry) 必 mismatch。
    复制/直传都显式带本夜 metadata(source), 再用本函数核「真的落地了」; 不过按上传失败处理。
    """
    from backup_source_proof import metadata
    if bucket is None:      # 默认值在调用时解析, 避免 import 时绑定(测试会 monkeypatch 模块级 BACKUP_BUCKET)
        bucket = BACKUP_BUCKET
    try:
        status, _body, headers = s3_request("HEAD", key, bucket=bucket, with_headers=True)
    except Exception as exc:  # noqa: BLE001 - 复核请求异常按复核失败处理, 走降级/重试语义
        return False, f"{type(exc).__name__}: {exc}"
    low = {k.lower(): str(v) for k, v in (headers or {}).items()}
    if status != 200:
        return False, f"HEAD status={status}"
    expected = metadata(source)
    mismatch = [f"{k}={low.get(k)!r}!={v!r}" for k, v in expected.items() if low.get(k) != v]
    if mismatch:
        return False, "metadata mismatch: " + ", ".join(mismatch)
    gz_size = (source.get("gzip") or {}).get("size")
    clen = low.get("content-length")
    if gz_size is not None and (clen is None or int(clen) != int(gz_size)):
        return False, f"content-length={clen} != gzip size={gz_size}"
    return True, ""


def _copy_staging_to_day_key(key, source):
    """staging -> 日 key 同桶服务端复制(REPLACE 本夜 proof 元数据)+ 复制后 HEAD 复核。

    返回 (ok, err)。source=None(无来源证明的调用)时保持旧 COPY 语义、不做元数据复核;
    任何复核不过返回 (False, 原因), 由调用方走回退直传/降级语义, 不静默。
    """
    from backup_source_proof import metadata
    copy_headers = {"x-amz-copy-source": f"/{BACKUP_BUCKET}/{quote(_PFDB_STAGING_KEY, safe='/')}"}
    if source is not None:
        copy_headers["x-amz-metadata-directive"] = "REPLACE"
        copy_headers.update(metadata(source))
    try:
        c_status, c_data = s3_request(
            "PUT", key, bucket=BACKUP_BUCKET, content_type="application/gzip",
            extra_headers=copy_headers)
        ok = (c_status == 200 and b"<CopyObjectResult" in c_data and b"<Error>" not in c_data)
        err = "" if ok else f"status={c_status} {c_data.decode('utf-8', errors='replace')[:200]}"
    except Exception as exc:  # noqa: BLE001 — 复制失败回退直传, 备份不可丢
        return False, f"{type(exc).__name__}: {exc}"
    if ok and source is not None:
        ok, err = _verify_day_key_proof(key, source, bucket=BACKUP_BUCKET)
    return ok, err


def _pfdb_upload_rounds():
    """public_fund 大库上传的进程内轮数(2026-12-03 P0-A, 默认 3, 上限 5)。

    病灶: 12-02 上传 60 分钟只到 12/14 片就返回 503, 距 systemd 3.5h 墙还剩 1h 却不做第二轮。
    每轮复用同一份 gz 与同一份 .r2_multipart_resume.json 台账, 第二轮只补缺片。
    """
    raw = (os.environ.get("R2_PFDB_UPLOAD_ROUNDS") or "").strip()
    try:
        n = int(raw)
    except ValueError:
        n = 3
    return max(1, min(n, 5))


def _pfdb_retry_backoff():
    """轮间退避秒数(默认 45, 0..300 可配, 测试/紧急时设 0)。"""
    raw = (os.environ.get("R2_PFDB_UPLOAD_RETRY_BACKOFF") or "").strip()
    try:
        v = float(raw)
    except ValueError:
        v = 45.0
    return max(0.0, min(v, 300.0))


def _pfdb_progress_summary(resume_chain, gz_size):
    """日志用: 当前台账已保留分片数/总分片数(读不到台账时如实写「无台账进度」)。"""
    entry = _load_multipart_resume_state().get(f"{BACKUP_BUCKET}/{resume_chain}")
    if not entry:
        return "无台账进度"
    try:
        total_parts = len(_multipart_part_sizes(gz_size))
    except ValueError:
        total_parts = "?"
    return f"台账已保留 {len(entry.get('parts') or {})}/{total_parts} 片"


def _backup_public_fund_db(dbdir, repo, today, receipt=None):
    """public_fund.db -> R2: 未变更跳过 -> 快照+gzip -> 分片上传 -> 周/月副本。

    返回 True=成功/已是最新, False=失败, None=源文件不存在(不计入总数, 不误报失败)。
    「未变更跳过」判据 = 源文件 size+mtime_ns 与上次成功备份台账一致: 数据没变就不重复传
    0.79GB(2026-10-25 实测 gz = 790,650,717 B; 重跑/非交易日省带宽); 源文件一变(采集写入)
    就照常传, 覆盖当日 key 拿最新内容。

    断点续传(2026-11-29 返修 BLOCK-1): 分片上传落在稳定 staging key `backup_db/public_fund.db.gz`,
    完成后服务端复制到当日 `backup/public_fund_<today>.db.gz`。这样「日 key 轮换」不再打断续传。

    身份口径(2026-12-03 P0-C): 改用 **gz sha256 内容身份**(确定性 gzip ⇒ 内容不变即逐字节相同),
    不再用源库 size+mtime_ns —— public_fund.db 每晚 21:10/21:22 被 FOF 净值采集写入, mtime 必变,
    旧身份导致跨晚续传从未命中。旧台账(size+mtime)仍兼容: 能逐位匹配则续传并升级为新口径。

    进程内重试(2026-12-03 P0-A): 上传失败按 R2_PFDB_UPLOAD_ROUNDS(默认 3)轮重试, 每轮复用
    同一 gz 与同一台账(只补缺片), 轮间 R2_PFDB_UPLOAD_RETRY_BACKOFF(默认 45s)退避;
    data 类失败(签名/权限/长度)不重试, 工作预算不足也不再开新轮。
    """
    import shutil, tempfile
    src = dbdir / "public_fund.db"
    if not src.exists():
        print(f"⚠ {src} 不存在，跳过")
        return None
    st_before = src.stat()
    state = _load_db_backup_state(repo)
    prev = state.get("public_fund.db") or {}
    # Only the existing backup_db caller decides whether this scheduled drill
    # needs a fresh upload. Standalone verify never creates or refreshes backups.
    require_source = receipt is not None and os.environ.get("R2_DB_BACKUP_REQUIRE_PUBLIC_FUND") == "1"
    if not require_source and prev.get("size") == st_before.st_size and prev.get("mtime_ns") == st_before.st_mtime_ns:
        # 跳过前核 R2 对象真实存在 + Content-Length==台账 gz_size(#312, 2026-11-01)：
        # 仅信本地台账会致「台账在但 R2 对象被删→连续跳过」漏传。head 异常/404/不匹配→不跳过(重传,
        # 安全侧: 宁可重传不漏传)。仅 public_fund 路径加该校验, 小库 cmd_upload_db 无 skip 不受影响。
        prev_key = prev.get("key")
        prev_gz_size = prev.get("gz_size")
        skip_ok = False
        if prev_key and prev_gz_size is not None:
            try:
                h_st, _etag, clen = s3_head(prev_key, bucket=BACKUP_BUCKET, keep_alive=True, with_len=True)
            except Exception as e:
                clen = None
                h_st = None
                print(f"  ⚠ public_fund.db head 校验异常({e!r}), 不跳过, 走重传")
            if h_st == 200 and clen is not None and int(clen) == prev_gz_size:
                skip_ok = True
            else:
                print(f"  ⚠ public_fund.db head 不匹配(status={h_st}, R2 len={clen} != 台账 gz_size={prev_gz_size}),"
                      f" 不跳过, 走重传")
        else:
            print(f"  ⚠ 台账缺 key/gz_size(prev={prev}), 不跳过, 走重传")
        if skip_ok:
            print(f"  public_fund.db 自上次备份({prev.get('date', '?')})未变更 + R2 对象核验存在, 跳过"
                  f"(省 {st_before.st_size // 1024 // 1024}MB 上传)")
            return True
    # 磁盘预检: 快照(≈源大小) + gz(≈30%) 必须放得下, 否则不冒险占满生产盘(全盘 59G 已用 89%)。
    need = int(st_before.st_size * 1.4)
    free = shutil.disk_usage(tempfile.gettempdir()).free
    if free < need:
        print(f"✗ public_fund.db 备份放弃: 临时目录可用 {free // 1024 // 1024}MB < 需要约 "
              f"{need // 1024 // 1024}MB(快照+gz); 未动生产盘")
        if receipt is not None:
            receipt.setdefault("degraded", []).append({
                "name": "public_fund", "kind": "space", "local_backup": "ok",
                "reason": f"临时目录可用 {free} bytes < 需要 {need} bytes"})
        return False
    tmpdir = tempfile.mkdtemp(prefix="r2-pfdb-gz-")
    gz = os.path.join(tmpdir, "public_fund.db.gz")
    try:
        key = f"backup/public_fund_{today}.db.gz"
        source = None if receipt is None else {
            "run_id": receipt["run_id"], "name": "public_fund", "bucket": BACKUP_BUCKET, "key": key}
        gz_size = _sqlite_snapshot_to_gz(src, gz, **({"source": source} if source is not None else {}))
        from backup_source_proof import metadata
        # BLOCK-1(2026-11-29 返修): key 每天变(backup/public_fund_<today>.db.gz)而 multipart
        # upload_id 绑定创建时的 key ⇒ 直接按日期 key 传永远续不上。改为:
        #   ① 分片上传到**稳定 staging key** `backup_db/public_fund.db.gz`(跨晚同一 key/同一
        #      upload_id 可续传), 身份用**源库 size+mtime_ns**(内容变了才重开), 台账按链名归档;
        #   ② 完成后同桶服务端复制到当日日备份 key(restore/verify/周月副本仍读日 key 不变),
        #      复制失败回退直传本地 gz(备份不丢)。
        # 注意(2026-12-07 生命周期更新): staging 对象只在「上传中/失败」期间常驻 —— 成功
        # (status==200 且日 key proof 复核通过)后在收尾处 DELETE, 失败保留供下一晚续传;
        # backup_db/ 前缀不参与 _prune_r2_backup 的分层清理(见 _PFDB_STAGING_KEY 注)。
        # 续传命中的正确性依赖两条(2026-11-29 B2 返修): ①gzip 确定性(MTIME=0) ⇒ 同一源库内容
        # 必得逐字节相同的 gz; ②日 key 复制 REPLACE 本夜元数据 + 复制后 HEAD 复核 ⇒ 来源证明自洽。
        # P0-C(2026-12-03): 身份改用 gz sha256(内容口径); source_size/mtime_ns 只为兼容旧台账。
        gz_fp = (source or {}).get("gzip") or {}
        if not gz_fp.get("sha256"):
            from backup_source_proof import fingerprint
            gz_fp = fingerprint(gz)
        identity = {"chain": "public_fund", "sha256": gz_fp["sha256"],
                    "source_size": st_before.st_size,
                    "source_mtime_ns": st_before.st_mtime_ns}
        # P0-A(2026-12-03): 进程内多轮重试 —— 每轮复用同一 gz + 同一台账, 只补缺片。
        rounds = _pfdb_upload_rounds()
        backoff = _pfdb_retry_backoff()
        status, data = 500, b""
        for round_no in range(1, rounds + 1):
            round_started = time.monotonic()
            status, data = _upload_file_to_key(
                _PFDB_STAGING_KEY, gz, "application/gzip", bucket=BACKUP_BUCKET,
                resume_identity=identity, resume_chain=_PFDB_STAGING_KEY,
                **({"extra_headers": metadata(source)} if source is not None else {}))
            if status == 200:
                if round_no > 1:
                    print(f"  ✓ public_fund.db 第 {round_no}/{rounds} 轮上传完成"
                          f"(本轮 {time.monotonic() - round_started:.0f}s)")
                break
            detail = data.decode("utf-8", errors="replace")[:300]
            kind = _classify_transfer_error(status=status, detail=detail)
            print(f"✗ public_fund.db 第 {round_no}/{rounds} 轮上传失败 status={status}"
                  f"(分类={kind}, 本轮 {time.monotonic() - round_started:.0f}s) {detail}; "
                  f"{_pfdb_progress_summary(_PFDB_STAGING_KEY, gz_size)}")
            if round_no >= rounds:
                break
            if kind == "data":
                print("  分类=data(签名/权限/长度类), 重试无意义, 不再重试", flush=True)
                break
            rem = _remaining_work()
            if rem is not None and rem <= backoff + 60:
                print(f"  ⚠ 剩余工作预算 {rem:.0f}s 不足以再跑一轮"
                      f"(退避 {backoff:.0f}s + 最少 60s), 停止重试", flush=True)
                break
            print(f"  ↻ {backoff:.0f}s 后重试同一 gz/同一台账(第 {round_no + 1}/{rounds} 轮)", flush=True)
            _work_sleep(backoff)
        if status == 200:
            # 同桶服务端复制 staging -> 当日日备份 key(B2 返修: REPLACE 本夜元数据 + HEAD 复核;
            # 续传命中时 staging 元数据停在旧夜, 不 REPLACE 来源证明必 mismatch)。
            copy_ok, copy_err = _copy_staging_to_day_key(key, source)
            if copy_ok:
                print(f"  ✓ 日备份副本(同桶服务端复制) -> {BACKUP_BUCKET}/{key}")
            else:
                print(f"  ⚠ 日备份服务端复制/复核失败({copy_err}), 回退直传到 {key}")
                # 回退直传必须带同一份 source 元数据: 来源证明校验 HEAD 的 run/source 字段,
                # 丢了会被 verify 判 unknown/not_verified(2026-11-29 返修回归实证)。
                status, data = _upload_file_to_key(
                    key, gz, "application/gzip", bucket=BACKUP_BUCKET, resume_identity=None,
                    **({"extra_headers": metadata(source)} if source is not None else {}))
                if status == 200 and source is not None:
                    ok_meta, why = _verify_day_key_proof(key, source, bucket=BACKUP_BUCKET)
                    if not ok_meta:
                        print(f"✗ 日备份直传后 proof 元数据复核失败({why}), 按上传失败处理")
                        status = 502
                        data = f"day key proof metadata verify failed: {why}".encode(
                            "utf-8", errors="replace")
        if status != 200:
            detail = data.decode("utf-8", errors="replace")[:300]
            kind = _classify_transfer_error(status=status, detail=detail)
            print(f"✗ public_fund.db status={status} (分类={kind}) {detail}")
            if receipt is not None:
                receipt.setdefault("degraded", []).append({
                    "name": "public_fund", "kind": kind, "local_backup": "ok",
                    "reason": f"status={status} {detail}"})
            return False
        print(f"✓ public_fund.db ({st_before.st_size // 1024 // 1024}MB -> "
              f"{gz_size // 1024 // 1024}MB gzip) -> {BACKUP_BUCKET}/{key} (私有桶)")
        # 2026-12-07 R2 压容量(用户拍板): 走到这里 = status==200 且日 key proof 复核已通过
        # (复制路径在 _copy_staging_to_day_key 内复核; 回退直传路径在上方 _verify_day_key_proof
        # 复核)。对 staging 发 DELETE —— 它与日 key 是同一内容的重复份, 常驻白占 0.94GB。
        # 失败/中止路径(上传失败/复制回退直传失败/proof 复核失败)在上方已 return False,
        # 绝不走到这里, staging 保留供下一晚续传; 删除失败只警告不判备份失败(残留=旧现状)。
        try:
            d_status, d_body = s3_request("DELETE", _PFDB_STAGING_KEY, bucket=BACKUP_BUCKET)
            if d_status in (200, 204):
                print(f"  ✓ staging 清理 -> {BACKUP_BUCKET}/{_PFDB_STAGING_KEY} "
                      f"(释放 {gz_size} B ≈ {gz_size // 1024 // 1024}MB)")
            else:
                detail = d_body.decode("utf-8", errors="replace")[:120] if isinstance(
                    d_body, (bytes, bytearray)) else d_body
                print(f"  ⚠ staging 清理失败 status={d_status}(不判备份失败; "
                      f"下一晚覆盖写不受影响): {detail}")
        except Exception as e:  # noqa: BLE001 — staging 清理失败绝不拖垮备份成功语义
            print(f"  ⚠ staging 清理异常(不判备份失败): {type(e).__name__}: {e}")
        if receipt is not None:
            receipt["objects"]["public_fund"] = source
        _maybe_upload_weekly_file("public_fund", gz, today)
        _maybe_upload_monthly_file("public_fund", gz, today)
        st_after = src.stat()
        if (st_after.st_size, st_after.st_mtime_ns) != (st_before.st_size, st_before.st_mtime_ns):
            print("  ⚠ 备份期间源库被写入, 本次不记「已备份」状态(下一轮会重传最新内容)")
        else:
            state["public_fund.db"] = {
                "size": st_before.st_size,
                "mtime_ns": st_before.st_mtime_ns,
                "date": today,
                "key": key,
                "gz_size": gz_size,
            }
            _save_db_backup_state(repo, state)
        return True
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def cmd_upload_db():
    """每日 DB 备份推 R2（异地防盘毁）+ 分层滚动清理(日/周/月)。

    sentiment.db -> backup/sentiment_YYYYMMDD.db.gz (日备份,4天)
                -> weekly/sentiment_YYYYMMDD.db.gz  (周备份,本周首次,7天/1周)
                -> monthly/sentiment_YYYYMMDD.db.gz (月备份,本月首次,30天/1月,#395)
    etf_national_team.db 同上(<name>=etf_national_team)。
    stock_daily.db 同上(<name>=stock_daily,2026-10-28 补入:本地两份重复副本停档后
    它是唯一没有异地备份的库)。
    sim_trade.db 同上(<name>=sim_trade,2026-12-03 G4 补入:模拟交易账本历史不可重算,
    冻结信号/成交/审计事件丢失即不可恢复; 缺文件=跳过, 不虚构对象)。
    public_fund.db 同一套三层前缀, 但走大库链路(快照+gzip+流式 multipart, 保留期更短:
    1/7/30, 见 _PUBLIC_FUND_RETENTION_DAYS 与 _backup_public_fund_db)。
    保留期 2026-12-07 用户拍板收紧(小库 14/28/365 → 4/7/90, 大库 7/28/180 → 2/7/30,
    R2 备份桶 51GB 压到稳态 ≈9GB; 依据 /tmp/r2-backup-bucket-audit-20261207.md);
    2026-12-09 用户拍板日备再 2→1(目标 R2 稳态 ≤10GB 且多留余量, 单份实测约 0.94GB;
    周备 7/月备 30 不变);
    2026-12-17 #395 用户拍板小库月备 90→30(「缩短 month」, 满窗 3份→1份, 稳态 ≤9GiB)。

    上传前 gzip 压缩（实测 sentiment.db 82MB->24MB,29%），R2 key 带 .gz 后缀。
    本地 .db 备份不变（backup_db.sh 仍存 .db，方便直接恢复），仅 R2 侧压缩。
    周月副本复用日备份已压缩的 payload(同 gz 内容,不同 prefix),不额外压缩;
    public_fund 的周副本(2026-10-27 起)改为同桶服务端复制(源=当日 backup/ key),不再重传 790MB。

    上传到 BACKUP_BUCKET(signal-backup2 独立账号私有桶,不绑公开域名,#178);
    _prune_r2_backup 分层清 signal-backup2(小库 backup/4 + weekly/7 + monthly/30,
    public_fund 按 per_name_days 覆盖为 1/7/30)。
    DB 路径取 $REPO/data（与 backup_db.sh 一致，launchd 下 REPO=trade-data）。"""
    import datetime as _dt, sqlite3, tempfile
    from backup_source_proof import atomic_json, metadata
    repo = Path(os.environ.get("REPO", str(ROOT)))
    dbdir = repo / "data"
    today = _dt.datetime.now().strftime("%Y%m%d")
    proof_path = os.environ.get("R2_DB_BACKUP_PROOF")
    run_id = os.environ.get("R2_DB_BACKUP_RUN_ID")
    if bool(proof_path) != bool(run_id):
        raise ValueError("source proof requires both R2_DB_BACKUP_PROOF and R2_DB_BACKUP_RUN_ID")
    receipt = {"schema": 1, "run_id": run_id, "complete": False, "objects": {}} if proof_path else None
    if receipt is not None:
        atomic_json(proof_path, receipt)  # invalidate any prior result before uploading
    targets = [
        ("sentiment.db", "sentiment"),
        ("etf_national_team.db", "etf_national_team"),
        # 2026-10-28 补入: 代码仓 data/*.db 与 staticdata/db 两份本地副本停档后, stock_daily.db
        # 只剩主库一份 ⇒ 必须进 R2 异地备份链(与 etf_national_team 同形态, 走小库默认 4/7/30 保留)。
        ("stock_daily.db", "stock_daily"),
        # 2026-12-03 G4 补入: 模拟交易账本(历史不可重算 —— 冻结信号/成交/审计事件),
        # 与其它库同走日/周/月三层(backup/ weekly/ monthly/), 保留期同小库默认 4/7/30。
        ("sim_trade.db", "sim_trade"),
    ]
    ok = 0
    degraded = []   # 远端上传降级(本地热备仍成功): 临时空间不足等环境原因, 不是数据损坏
    for fname, name in targets:
        src = dbdir / fname
        if not src.exists():
            print(f"⚠ {src} 不存在，跳过")
            continue
        key = f"backup/{name}_{today}.db.gz"
        source = None if receipt is None else {
            "run_id": run_id, "name": name, "bucket": BACKUP_BUCKET, "key": key}
        # Read an owned SQLite snapshot, including committed WAL, never the live file.
        try:
            # 2026-11-28: 快照+gzip 直接进内存(gz 不落盘), 磁盘峰值只剩快照 raw;
            # 空间不足时 InsufficientTempSpace 单独归为「远端上传降级」, 本地热备不受影响。
            payload = _snapshot_gz_payload(src, **({"source": source} if source is not None else {}))
            status, data = s3_request("PUT", key, payload, bucket=BACKUP_BUCKET,
                                      **({"extra_headers": metadata(source)} if source is not None else {}))
        except InsufficientTempSpace as exc:
            degraded.append({"name": name, "kind": "space",
                             "reason": str(exc), "local_backup": "ok"})
            print(f"✗ {fname} 远端上传降级(临时空间不足; 本地热备已完成, 不计数据失败): {exc}")
            continue
        except (OSError, ValueError, sqlite3.Error, http.client.HTTPException) as exc:
            # This DB has no successful entry; keep uploading the other targets.
            kind = _classify_transfer_error(exc=exc)
            degraded.append({"name": name, "kind": kind, "reason": str(exc),
                             "local_backup": "ok"})
            print(f"✗ {fname} 快照/压缩/上传失败 ({type(exc).__name__}, 分类={kind}): {exc}")
            continue
        if status == 200:
            ok += 1
            if receipt is not None:
                receipt["objects"][name] = source
                atomic_json(proof_path, receipt)
            print(f"✓ {fname} (snapshot -> {len(payload) // 1024}KB gzip) "
                  f"-> {BACKUP_BUCKET}/{key} (私有桶)")
            # 日备份成功后,判断是否本周/本月首次,是则上传周/月副本(复用 payload)
            _maybe_upload_weekly(name, payload, today)
            _maybe_upload_monthly(name, payload, today)
        else:
            detail = data.decode("utf-8", errors="replace")[:300]
            kind = _classify_transfer_error(status=status, detail=detail)
            degraded.append({"name": name, "kind": kind, "reason": f"status={status} {detail}",
                             "local_backup": "ok"})
            print(f"✗ {fname} status={status} (分类={kind}) {detail}")
    # public_fund.db 大库(2.9G): 走独立快照/流式链路; 不存在时 None=不计入分母, 不误报失败。
    try:
        pf_ok = _backup_public_fund_db(dbdir, repo, today, **({"receipt": receipt} if receipt is not None else {}))
    except (OSError, ValueError, sqlite3.Error, http.client.HTTPException) as exc:
        kind = _classify_transfer_error(exc=exc)
        print(f"✗ public_fund.db 快照/压缩/上传失败 ({type(exc).__name__}, 分类={kind}): {exc}")
        if receipt is not None:
            receipt.setdefault("degraded", []).append({
                "name": "public_fund", "kind": kind, "local_backup": "ok",
                "reason": f"{type(exc).__name__}: {exc}"})
        pf_ok = False
    total = len(targets) + (0 if pf_ok is None else 1)
    if pf_ok:
        ok += 1
    # 2026-12-07 用户拍板: 小库 4/7/90 + public_fund 按日/周/月 1/7/30(2026-12-09 日备再 2→1);
    # 2026-12-17 #395 用户拍板小库月备 90→30(满窗 3份→1份, 稳态 ≤9GiB)。
    # #393(2026-12-17): 天数改引顶部参数集中区常量(单一事实源), 值不变零行为漂移。
    _prune_r2_backup(keep_days=R2_BACKUP_KEEP_DAYS, weekly_days=R2_BACKUP_WEEKLY_DAYS,
                      monthly_days=R2_BACKUP_MONTHLY_DAYS,
                      per_name_days=_PUBLIC_FUND_RETENTION_DAYS)
    # 2026-12-07 R2 压容量第二批(用户拍板): 备份收尾后自动清 protected-versions
    # overfit_monitor 两键的逐日旧版快照(apply=True, 窗口 1 天, 保留三类同 nav, 详见
    # _prune_protected_data_versions)。异常只打 R2_PROTECTED_DATA_PRUNE 警告到 stderr
    # **不改备份 rc**(备份上传已完成; 清理失败下一晚自动重试); env R2_PROTECTED_PRUNE_DISABLE=1
    # 与 nav 自动链路同开关, 一并关掉。
    if (os.environ.get("R2_PROTECTED_PRUNE_DISABLE") or "").strip() == "1":
        print("[upload-db] R2_PROTECTED_PRUNE_DISABLE=1, 跳过 protected-versions overfit 旧版清理")
    else:
        try:
            _prune_protected_data_versions(apply=True)
        except Exception as e:  # noqa: BLE001 — 自动清理绝不能拖垮备份退出码
            print("R2_PROTECTED_DATA_PRUNE: " + json.dumps({
                "error": f"{type(e).__name__}: {e}"[:400],
                "action": "prune-failed-db-backup-unaffected"}, ensure_ascii=False),
                file=sys.stderr, flush=True)
    if receipt is not None:
        receipt["complete"] = ok == total
        # 降级明细: 小库空间不足 + public_fund 失败/空间不足; backup_db.sh 用它区分
        # 「本地热备成功、远端降级」与「本地备份失败」, 并合并成一条告警。
        merged = list(receipt.get("degraded") or [])
        for item in degraded:
            if item not in merged:
                merged.append(item)
        receipt["degraded"] = merged
        atomic_json(proof_path, receipt)
        print(f"DB source proof run={run_id} complete={receipt['complete']} path={proof_path}")
    print(f"DB 上传 {ok}/{total} -> {BACKUP_BUCKET}/backup/ ({today})")
    if degraded:
        kinds = sorted({d.get("kind", "unknown") for d in degraded})
        print(f"DB 上传降级 {len(degraded)} 项(本地热备已完成; 分类={','.join(kinds)}): "
              + "; ".join(f"{d.get('name')}:{d.get('kind')}" for d in degraded))
    if ok != total:
        sys.exit(1)


def cmd_upload_state_capture(set_dir):
    """「完整可恢复集合」成套归档上传(备份工作包二, 2026-11-14)。

    backup_db.sh 的 STATE_CAPTURE_ENABLED=1 链在 backup_state_capture.py 产出集合目录后
    调本命令: tar.gz 打包集合(含 manifest) -> BACKUP_BUCKET backup/state_YYYYMMDD.tar.gz。

    - proof 机制复用 backup_db.sh→upload-db 同款契约: R2_STATE_CAPTURE_PROOF 与
      R2_STATE_CAPTURE_RUN_ID 成对传(只传一个 = 报错), receipt 结构同 r2-db-source-*
      (schema:1 + run_id + complete + objects), 对象 run 绑定元数据同 metadata()。
    - 保留: backup/state_*.tar.gz 自带 7 天滚动清理(2026-12-24 #429 D1 由 14 收紧; _prune_layer 的 .db.gz 正则
      不匹配本前缀, 单独清理); 与 backup/ 层 DB 日备同一保留口径。
    - 上传成功前不得删除本地集合(任务书「归档接线」): 本命令不删任何本地文件;
      上传成功后回写 manifest.archive(F3: 本地集合由 backup_state_capture.py 的
      --prune-days=RETAIN_DAYS 滚动清理, 只删 archive.status=uploaded 且超期的
      <backup_dir>/state-capture-sets/<YYYYMMDD_HHMM-8hex> 目录)。
    - 本命令不发通知(告警契约归 backup_db.sh 既有链)。
    """
    import datetime as _dt, tarfile, tempfile, shutil
    from backup_source_proof import atomic_json, metadata
    set_dir = Path(set_dir).resolve()
    manifest_path = set_dir / "manifest.json"
    if not manifest_path.is_file():
        sys.exit(f"不是状态集集合目录(缺 manifest.json): {set_dir}")
    manifest = json.loads(manifest_path.read_text())
    if manifest.get("schema") != "trade-state-capture-v1":
        sys.exit(f"不是状态集集合目录(缺 trade-state-capture-v1 manifest): {set_dir}")
    if not manifest.get("uploadable", False):
        sys.exit(f"集合不可上传(status={manifest.get('status')}), 拒绝归档不完整集合: {set_dir}")
    proof_path = os.environ.get("R2_STATE_CAPTURE_PROOF")
    run_id = os.environ.get("R2_STATE_CAPTURE_RUN_ID")
    if bool(proof_path) != bool(run_id):
        raise ValueError("state capture proof requires both R2_STATE_CAPTURE_PROOF and R2_STATE_CAPTURE_RUN_ID")
    receipt = {"schema": 1, "run_id": run_id, "complete": False,
               "objects": {}} if proof_path else None
    if receipt is not None:
        atomic_json(proof_path, receipt)  # 上传前先作废旧结果(同 upload-db 契约)
    today = _dt.datetime.now().strftime("%Y%m%d")
    key = f"backup/state_{today}.tar.gz"
    source = None if receipt is None else {
        "run_id": run_id, "name": "state_capture", "bucket": BACKUP_BUCKET, "key": key}
    manifest_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    files_in_set = sorted(p.relative_to(set_dir).as_posix()
                          for p in set_dir.rglob("*") if p.is_file())
    tmpdir = tempfile.mkdtemp(prefix="r2-state-capture-")
    try:
        tar_path = os.path.join(tmpdir, f"state_{today}.tar.gz")
        h = hashlib.sha256()
        with tarfile.open(tar_path, "w:gz", compresslevel=6) as tar:
            tar.add(set_dir, arcname=f"state-capture/{manifest['capture_set_id']}")
        with open(tar_path, "rb") as f:
            for part in iter(lambda: f.read(1 << 20), b""):
                h.update(part)
        gz_sha, gz_size = h.hexdigest(), os.path.getsize(tar_path)
        # G3/G4(2026-11-15): 备用机清单契约要求 state 项带解压体 sha256/size
        # (files[].sha256_uncompressed / size_uncompressed); 纯新增字段, 不改既有语义。
        uncompressed_sha, uncompressed_size = _gzip_uncompressed_fingerprint(tar_path)
        status, data = _upload_file_to_key(
            key, tar_path, "application/gzip", bucket=BACKUP_BUCKET,
            **({"extra_headers": metadata(source)} if source is not None else {}))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    if status != 200:
        print(f"✗ state capture 上传失败 status={status} {data.decode('utf-8', errors='replace')[:300]}")
        sys.exit(1)
    print(f"✓ state capture ({len(files_in_set)} 文件, {gz_size // 1024}KB gzip) "
          f"-> {BACKUP_BUCKET}/{key} (私有桶)")
    if receipt is not None:
        receipt["objects"]["state_capture"] = {**source,
                                              "manifest_sha256": manifest_sha,
                                              "gzip": {"sha256": gz_sha, "size": gz_size,
                                                       "uncompressed_sha256": uncompressed_sha,
                                                       "uncompressed_size": uncompressed_size},
                                              "files": len(files_in_set)}
        receipt["complete"] = True
        atomic_json(proof_path, receipt)
        print(f"state capture source proof run={run_id} complete=true path={proof_path}")
    # 审查二轮 #3: 先写集合内 `.uploaded` 标记 —— manifest 回写失败(磁盘满等)时,
    # prune 靠「标记存在 OR manifest uploaded」仍能认出已上传, 不会永久堆积。
    from backup_state_capture import write_upload_marker
    marker_path = None
    try:
        marker_path = write_upload_marker(
            set_dir, object_key=key, bucket=BACKUP_BUCKET,
            gzip_sha256=gz_sha, gzip_size=gz_size, run_id=run_id)
        print(f"  .uploaded 标记: {marker_path}")
    except OSError as exc:
        print(f"⚠ .uploaded 标记写入失败({type(exc).__name__}: {exc}), 依赖 manifest 回写")
    # 回写 manifest.archive(本地集合与 R2 对象对账依据; 双保险, 照常做)
    manifest["archive"] = {"status": "uploaded", "key": key, "bucket": BACKUP_BUCKET,
                            "gzip_sha256": gz_sha, "gzip_size": gz_size,
                            "manifest_sha256": manifest_sha,
                            "uploaded_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                            "run_id": run_id}
    try:
        atomic_json(manifest_path, manifest)
    except OSError as exc:
        # 上传本体已成功: 收尾写失败不回溯成上传失败(marker 在 ⇒ prune 仍认已上传)。
        print(f"⚠ manifest.archive 回写失败({type(exc).__name__}: {exc}); "
              + ("已由 .uploaded 标记保证 prune 识别" if marker_path
                 else "本地集合将按 not_uploaded 保留(不误删)"))
    _prune_state_captures()


def _prune_state_captures(keep_days=None, bucket=None, now=None):
    """删 backup/state_YYYYMMDD.tar.gz 超过 keep_days 的旧集合(_prune_layer 的 .db.gz
    正则不匹配 tar.gz, 状态集单独清理, 防无限堆积)。keep_days 缺省取 #393 参数区
    R2_STATE_CAPTURE_KEEP_DAYS(7, 2026-12-24 #429 D1 由 14 收紧, 与 backup/ 层同口径)。
    #393(2026-12-17, F2 返修): 底线对账(当日 key 独立构造)+单轮上限(_prune_safety_check)
    +删除失败告警(约束3/5)+ now 测试注入(L51)。"""
    import re, datetime as _dt
    keep_days = keep_days if keep_days is not None else R2_STATE_CAPTURE_KEEP_DAYS
    bkt = bucket or BACKUP_BUCKET
    now = now or _dt.datetime.now()
    keys = _list_keys("backup/", bucket=bkt)
    stale = []
    for key in keys:
        m = re.search(r"^backup/state_(\d{8})\.tar\.gz$", key)
        if not m:
            continue
        kd = _dt.datetime.strptime(m.group(1), "%Y%m%d")
        if kd < now - _dt.timedelta(days=keep_days):
            stale.append(key)
    if not stale:
        return 0
    # #393 约束5(F2 返修: 独立构造底线): 当日 state key 永不可删(独立字符串构造, 与
    # stale 判定的日期解析路径解耦; keep_days 配 0/负或 cutoff 算错即拦截)+单轮上限。
    keep_keys = {f"backup/state_{now.strftime('%Y%m%d')}.tar.gz"}
    ok, reason = _prune_safety_check(bkt, "backup/state_*", stale, keep_keys)
    if not ok:
        print(f"  ⚠ state capture prune 安全检查不过({reason}), 本轮中止删除")
        return 0
    deleted = 0
    failed = []
    for key in stale:
        st, _ = s3_request("DELETE", key, bucket=bkt, keep_alive=True)
        if st == 204:
            deleted += 1
            print(f"  删除旧 {bkt}/{key}")
        else:
            failed.append(key)
            print(f"  ⚠ 删除失败 {bkt}/{key} status={st}")
    if failed:  # #393 约束3
        _notify_prune_alert(bkt, "backup/state_*", "delete-failed",
                            f"{len(failed)}/{len(stale)} 个过期 state 集合删除失败", sample=failed)
    if deleted:
        print(f"state capture 旧集合清理 {deleted} 个 (> {keep_days} 天)")
    return deleted


def cmd_upload_decommissioned(local, key_name):
    """退役归档上传到 R2 signal-backup2 私有桶 decommissioned/ 前缀(独立前缀,不进 _prune)。

    用于本地大件/历史 bak 清理时的异地归档:git 不进大文件,manifest+恢复脚本进 git,
    数据本体进 R2 私有桶 decommissioned/(不受 backup//weekly//monthly/ 滚动清理影响,天然长期留存)。

    两个子模式:
      upload-decommissioned <local_path> <key_name>
        gzip 压缩上传,key = decommissioned/<key_name>。
        local 以 .gz/.tar.gz 结尾视为已压缩,直接读取原始字节上传(不二次 gzip)。
      参考 cmd_upload_claude_backup 的 gzip+s3_request(PUT) 范式;key_name=上传后 R2 文件名,
        自动加 decommissioned/ 前缀。R2 key 建议带日期(如 xxx-20260903.gz)便于反查上传时刻。
    """
    import gzip, tempfile, shutil
    src = Path(local)
    if not src.exists():
        sys.exit(f"文件不存在: {src}")
    key = f"decommissioned/{key_name}"
    src_size = src.stat().st_size
    # 流式分片(#316, 2026-11-01): >_MULTIPART_THRESHOLD(100MB) 走 _upload_multipart_file@1130 流式
    # 分片(每片现读现传, 峰值 ≈ 并发×片大小, 不整文件进内存); ≤阈值保持单 PUT。
    # 已 .gz/.tar.gz 直接流式上传原始文件; 未压缩文件先落盘临时 gz 再按大小走流式/单 PUT,
    # 上传完删 temp(禁 read_bytes 整文件进内存)。
    already_gz = src.name.endswith((".gz", ".tar.gz"))
    tmpdir = None
    try:
        if already_gz:
            upload_path = str(src)
            size_note = f"{src_size // 1024}KB(已压缩直传)"
        else:
            tmpdir = tempfile.mkdtemp(prefix="r2-decom-gz-")
            gz_path = os.path.join(tmpdir, src.name + ".gz")
            with open(src, "rb") as fin, gzip.GzipFile(gz_path, "wb", compresslevel=6, mtime=0) as gout:
                shutil.copyfileobj(fin, gout, length=1024 * 1024)
            upload_path = gz_path
            gz_size = os.path.getsize(gz_path)
            size_note = f"{src_size // 1024}KB -> {gz_size // 1024}KB gzip"
        if os.path.getsize(upload_path) >= _MULTIPART_THRESHOLD:
            status, data = _upload_multipart_file(key, upload_path, "application/gzip", bucket=BACKUP_BUCKET)
        else:
            with open(upload_path, "rb") as f:
                status, data = s3_request("PUT", key, f.read(), content_type="application/gzip", bucket=BACKUP_BUCKET)
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)
    if status == 200:
        print(f"✓ {src.name} ({size_note}) -> {BACKUP_BUCKET}/{key} (私有桶,退役归档)")
        return key
    sys.exit(f"✗ 上传失败 {key} status={status} {data.decode('utf-8', errors='replace')[:300]}")


def cmd_upload_claude_backup(local_path=None):
    """上传 Claude 自我备份 tar.gz 到 R2 signal-backup2 私有桶 claude-backup/ 前缀。

    backup_claude_self.sh(launchd 03:17)tar 打包后调本命令推云端异地备份。
    local_path=None 时取 ~/.claude/backups/daily/ 最新 claude-self-YYYYMMDD.tar.gz。
    R2 key = claude-backup/claude-self-YYYYMMDD.tar.gz(独立前缀,与 backup/ 的 .db.gz 区分)。
    按用户定"简单起见先不删 R2 旧的",R2 端不做滚动清理(R2 存储便宜,本地 30 天滚动已够)。
    content_type 显式 application/gzip(.tar.gz 不在 _CONTENT_TYPE_MAP,否则回退 octet-stream)。
    """
    import re
    if local_path:
        src = Path(local_path)
    else:
        backup_dir = Path.home() / ".claude/backups/daily"
        files = sorted(backup_dir.glob("claude-self-*.tar.gz"))
        if not files:
            sys.exit(f"无 claude-self 备份: {backup_dir}/claude-self-*.tar.gz")
        src = files[-1]
    if not src.exists():
        sys.exit(f"备份文件不存在: {src}")
    m = re.search(r"claude-self-(\d{8})\.tar\.gz$", src.name)
    if not m:
        sys.exit(f"文件名日期解析失败: {src.name}")
    date_str = m.group(1)
    key = f"claude-backup/claude-self-{date_str}.tar.gz"
    # 流式分片(同 #316 模式, 2026-11-01): >_MULTIPART_THRESHOLD(100MB) 走 _upload_multipart_file@1130
    # 流式分片(每片现读现传, 峰值 ≈ 并发×片大小, 不整文件进内存, 防 OOM);
    # ≤阈值保持单 PUT。备份恒为 .tar.gz(已压缩), 直接按原始文件流式上传, 无需 temp gz。
    upload_path = str(src)
    src_size = os.path.getsize(upload_path)
    if src_size >= _MULTIPART_THRESHOLD:
        status, data = _upload_multipart_file(key, upload_path, "application/gzip", bucket=BACKUP_BUCKET)
    else:
        with open(upload_path, "rb") as f:
            status, data = s3_request("PUT", key, f.read(), content_type="application/gzip", bucket=BACKUP_BUCKET)
    if status == 200:
        print(f"✓ {src.name} ({src_size // 1024}KB) -> {BACKUP_BUCKET}/{key} (私有桶)")
    else:
        sys.exit(f"✗ 上传失败 status={status} {data.decode('utf-8', errors='replace')[:300]}")


def cmd_download_latest_db(name, out_dir=None):
    """从 BACKUP_BUCKET 下载 backup/<name>_YYYYMMDD.db[.gz] 最新一份，返回解压后 .db 路径。

    用于 verify_backup.sh 恢复演练：列 backup/<name>_ 下所有 key，按 key 名日期降序
    取最新，GET 下载；若 key 带 .gz 后缀则 gunzip 解压后返回 .db 路径。
    兼容 .db（旧，2026-07-15 前）与 .db.gz（新，压缩上传后）两种格式（与
    _prune_r2_backup 正则一致）。

    进度信息 print 到 stderr，最终 .db 绝对路径 print 到 stdout（便于 bash 捕获）。
    out_dir=None 用临时目录；指定则放指定目录（verify_backup.sh 传统一临时目录）。
    """
    import re, gzip, tempfile
    keys = _list_keys(f"backup/{name}_", bucket=BACKUP_BUCKET)
    dated = []
    for k in keys:
        m = re.search(r"(\d{8})\.db(?:\.gz)?$", k)
        if m:
            dated.append((m.group(1), k))
    if not dated:
        sys.exit(f"无 {name} 备份 key in {BACKUP_BUCKET}/backup/{name}_*")
    dated.sort(reverse=True)  # 日期降序，取最新
    date_str, latest_key = dated[0]
    is_gz = latest_key.endswith(".gz")
    print(f"最新 {name} 备份: {BACKUP_BUCKET}/{latest_key} (日期 {date_str})", file=sys.stderr)
    status, data = s3_request("GET", latest_key, bucket=BACKUP_BUCKET)
    if status != 200:
        sys.exit(f"下载失败 {latest_key} status={status} {data.decode('utf-8', errors='replace')[:300]}")
    out_dir = out_dir or tempfile.mkdtemp(prefix=f"verify-{name}-")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    db_path = out_dir / f"{name}_{date_str}.db"
    if is_gz:
        db_path.write_bytes(gzip.decompress(data))
        print(f"✓ 下载 {len(data)}B(gz) -> gunzip -> {db_path} ({db_path.stat().st_size}B)", file=sys.stderr)
    else:
        db_path.write_bytes(data)
        print(f"✓ 下载 {len(data)}B -> {db_path}", file=sys.stderr)
    print(str(db_path))  # 路径到 stdout，供 bash 捕获
    return str(db_path)


def _large_json_staticdata_repo():
    """解析 staticdata 备份 git 仓库路径(env STATICDATA_REPO > pick_repo.staticdata_root()), 云上单仓回退(同
    staticdata_backup_async.sh L50-52 / large_json_excludes.py)。"""
    repo = Path(os.environ.get("STATICDATA_REPO", "").strip() or staticdata_root())
    if not (repo / ".git").is_dir():
        git_repo = os.environ.get("GIT_REPO", "")
        if git_repo and Path(f"{git_repo}-staticdata/.git").is_dir():
            repo = Path(f"{git_repo}-staticdata")
    if not (repo / ".git").is_dir():
        sys.exit(f"✗ staticdata 仓库不存在(.git 缺失): {repo}")
    return repo


def _tier_of_today(today_str):
    """保留档位判定: 日(总是) + 周(周日那份) + 月(每月1号那份)。"""
    import datetime as _dt
    d = _dt.datetime.strptime(today_str, "%Y-%m-%d").date()
    tier = ["日"]
    if d.isoweekday() == 7:
        tier.append("周")
    if d.day == 1:
        tier.append("月")
    return "+".join(tier)


def _prune_large_json_legacy(bucket=None, dry_run=False):
    """逃生门专用: large-json/ 前缀**旧分层滚动清理**(从 #126 固定前缀改造前实现原样恢复,
    2026-09-30 返工:e01f2a045~1 版本, 逃生门 `R2_LARGE_JSON_DATE_PREFIX=1` 走此路径, 保证
    「逃生门=完整回旧行为」——key 形态回旧按天键, 保留策略也回旧, 不把逃生门产生的按天键
    当新机制 legacy 统一 7 天清掉):

      - 日档: 保留最近 14 天(含今天)的 large-json/<YYYY-MM-DD>/ 目录。
      - 周档: 周日生成的目录, 保留最近 8 个存在的周日目录(ISO 周日=一周最后一天)。
      - 月档: 每月1号生成的目录, 保留最近 12 个存在的1号目录。
    任一目录被任一层保留 = 整目录 key 保留; 否则 DELETE(幂等, 重跑无害)。

    dry_run=True 只列不删(读侧零污染, 自测/人工预演用; 原实现无此参数, 返工加, 不动删除语义)。"""
    import re
    import datetime as _dt
    bkt = bucket or BACKUP_BUCKET
    keys = _list_keys("large-json/", bucket=bkt)
    by_date = {}
    for k in keys:
        m = re.match(r"large-json/(\d{4}-\d{2}-\d{2})/", k)
        if m:
            by_date.setdefault(m.group(1), []).append(k)
    if not by_date:
        return 0
    dates = sorted(by_date)
    today = _dt.datetime.now().date()
    keep = set()
    # 日档: 最近 14 天(含今天)
    for d in dates:
        dd = _dt.datetime.strptime(d, "%Y-%m-%d").date()
        if (today - dd).days < 14:
            keep.add(d)
    # 周档: 最近 8 个存在的周日目录
    sundays = [d for d in dates
               if _dt.datetime.strptime(d, "%Y-%m-%d").date().isoweekday() == 7]
    keep.update(sundays[-8:])
    # 月档: 最近 12 个存在的每月1号目录
    firsts = [d for d in dates if d.endswith("-01")]
    keep.update(firsts[-12:])
    deleted = 0
    for d in dates:
        if d in keep:
            continue
        if dry_run:
            print(f"  [dry-run] 将删旧日期目录 {d} 的 {len(by_date[d])} 个 key")
            deleted += len(by_date[d])
            continue
        for k in by_date[d]:
            st, _ = s3_request("DELETE", k, bucket=bkt, keep_alive=True)
            if st in (204, 404):
                deleted += 1
            else:
                print(f"  ⚠ 删除失败 {bkt}/{k} status={st}")
    if deleted:
        print(f"{bkt} large-json/ 滚动清理共 {deleted} 个旧 key(保留 {len(keep)} 个目录: 日14天+周8周+月12月)"
              + (" [dry-run 未执行]" if dry_run else ""))
    else:
        print(f"{bkt} large-json/ 无待清理旧日期目录(保留 {len(keep)} 个目录: 日14天+周8周+月12月)"
              + (" [dry-run 未执行]" if dry_run else ""))
    return deleted


def _prune_large_json(bucket=None, dry_run=False):
    """large-json/ 前缀清理(#126 固定前缀改造后, 2026-09-30):

      - 逃生门(`R2_LARGE_JSON_DATE_PREFIX=1`): 完整回旧行为, 走 _prune_large_json_legacy——
        旧分层保留(日14天+周8周+月12月), 防止逃生门长期运行时把按天键当 7 天 legacy 清掉
        (R2 灾备快照只留 7 天的语义矛盾, 2026-09-30 返工修)。
      - 默认(固定前缀):
          - legacy 日期目录(large-json/<YYYY-MM-DD>/): 一次性清理, 给 7 天宽限期——新固定前缀机制
            首跑未完成/过渡期历史快照还可能需要读, 早于 7 天前的旧日期目录整目录 DELETE(幂等, 重跑无害)。
          - 固定前缀 large-json/<rel>.gz: 唯一完整副本(git 已 rm --cached 移出, R2 只有这一份),
            **不做滚动删除**(日14天/周8周/月12月旧语义只适用于按天键, 固定前缀下变成 no-op, 删除=丢唯一副本)。

    补预算保护(原实现无界, #126 修): 单轮最多删 R2_LARGE_JSON_PRUNE_LIMIT 个 key(默认 3000),
    防大枚举+删除拖垮上传轮; 超限留待下轮。dry_run=True 只列不删(读侧零污染, 自测/人工预演用)。"""
    import re
    import datetime as _dt
    if os.environ.get("R2_LARGE_JSON_DATE_PREFIX", "") == "1":
        # 逃生门 = 完整回旧行为(旧分层保留), 不按新机制 7 天宽限清理。
        # ⚠️ 逃生门路径无 R2_LARGE_JSON_PRUNE_LIMIT 预算保护(旧行为, 默认模式才有预算)——
        #   有意保留: 逃生门=一键回退旧行为, 加预算会与旧行为漂移(旧分层保留本身有周/月档约
        #   束); 若日后给 R2_LARGE_JSON_* 预算语义, 勿假设逃生门也有。见 docs/ops/126-*.md §9。
        return _prune_large_json_legacy(bucket=bucket, dry_run=dry_run)
    bkt = bucket or BACKUP_BUCKET
    try:
        _limit = int(os.environ.get("R2_LARGE_JSON_PRUNE_LIMIT") or "3000")
    except ValueError:
        _limit = 3000
    keys = _list_keys("large-json/", bucket=bkt)
    legacy_by_date = {}
    flat_count = 0
    for k in keys:
        m = re.match(r"large-json/(\d{4}-\d{2}-\d{2})/", k)
        if m:
            legacy_by_date.setdefault(m.group(1), []).append(k)
        else:
            flat_count += 1
    if not legacy_by_date:
        return 0
    today = _dt.datetime.now().date()
    deleted = 0
    for d in sorted(legacy_by_date):
        if deleted >= _limit:
            break
        try:
            dd = _dt.datetime.strptime(d, "%Y-%m-%d").date()
        except ValueError:
            continue
        if (today - dd).days < 7:
            # 7 天宽限期内的旧日期目录保留(过渡期快照仍可能被读)
            continue
        if dry_run:
            print(f"  [dry-run] 将删 legacy 目录 {d} 的 {len(legacy_by_date[d])} 个 key")
            deleted += len(legacy_by_date[d])
            continue
        for k in legacy_by_date[d]:
            if deleted >= _limit:
                break
            st, _ = s3_request("DELETE", k, bucket=bkt, keep_alive=True)
            if st in (204, 404):
                deleted += 1
            else:
                print(f"  ⚠ 删除失败 {bkt}/{k} status={st}")
    if deleted:
        print(f"{bkt} large-json/ 清理旧日期目录(legacy) {deleted} 个 key"
              f"(固定前缀 {flat_count} 个保留, 唯一副本不滚动删)"
              + (" [dry-run 未执行]" if dry_run else ""))
    else:
        print(f"{bkt} large-json/ 无待清理旧日期目录(固定前缀 {flat_count} 个唯一副本保留)")
    return deleted


def _write_large_json_manifest(rows, today_str, date_prefix=False):
    """自动重写 <staticdata仓库>/docs/large-json-backup-manifest.md(排除对象 ↔ R2 副本索引, 不手工维护)。

    归属(#115, 2026-09-27, 用户拍板): 写 staticdata 备份仓库 = async/sync 的 `git add -A` 提交对象,
    否则写 trade 仓库(ROOT/docs/)没有任何环节提交它, async 每跑必留一个 M 脏文件(表体是每日快照
    索引, 内容天然天天变, 光"提交一次"治不了)。新路径 = _large_json_staticdata_repo()/docs/
    (读 STATICDATA_REPO 显式路径, 云上单仓回退 GIT_REPO-staticdata)。
    STATICDATA_REPO 不可用(.git 缺失)→ _large_json_staticdata_repo() 非零退出报错, 绝不静默不写
    (回退旧路径=复发本 bug: trade 仓库孤儿脏文件 + 恢复侧双路径本来就兼容, 没有回退必要)。

    固定头部内嵌恢复侧说明(2026-09-26 审查整改, feat/large-json-r2-core): 恢复侧分支
    feat/large-json-r2-restore 写的说明文要点并入生成器头部, 防整体重写把恢复指引覆盖成简表头。

    #126(2026-09-30): 默认固定前缀 key(large-json/<rel>.gz, 唯一副本, 保留档位=「永久(唯一副本)」,
    不滚动删); date_prefix=True(逃生门 R2_LARGE_JSON_DATE_PREFIX=1)回旧按天键, 档位沿用 _tier_of_today。

    幂等(#115, 2026-09-26): 头部时间戳只到日期(not 时分秒)——否则同内容每次跑 manifest 都变一行,
    async 每跑必留一个 M 脏文件(sync 每 ~30min 一次 churn 更密)。表内「生成时间」列本来就只用日期, 不受影响。
    """
    import datetime as _dt
    repo = _large_json_staticdata_repo()          # #115: 写 staticdata 仓库; .git 缺失 → 非零退出(不静默不写)
    out = repo / "docs" / "large-json-backup-manifest.md"
    now = _dt.datetime.now().strftime("%Y-%m-%d")
    tier = _tier_of_today(today_str) if date_prefix else "永久(唯一副本, 不滚动删)"
    lines = [
        "# large-json 备份清单(large-json-backup-manifest)",
        "",
        f"> 由 `scripts/upload_r2.py upload-large-json` 自动生成({now}), 勿手改。",
        "",
        "## 机制一句话",
        "",
        "staticdata 备份仓库 7 个 >20MB JSON(共 ~319MB)已移出 git 跟踪(备份天天 `skip_oversize`",
        "不 commit 的根因), 改走 R2 私有桶 `signal-backup2` 的 `large-json/` 前缀版本化快照。",
        "",
    ]
    if date_prefix:
        lines.extend([
            "- key 格式(逃生门 R2_LARGE_JSON_DATE_PREFIX=1): `large-json/<YYYY-MM-DD>/<相对 data/ 的路径>.gz`",
            "  回旧按天键行为; 保留档位沿用旧分层滚动(见下), 不按固定前缀的 7 天宽限清理。",
            "- 保留档位: 日档最近 14 天(含今天) + 周档最近 8 个周日 + 月档最近 12 个 1 号,",
            "  任一目录被任一层保留=整目录保留(与 `_prune_large_json_legacy` 一致)。",
        ])
    else:
        lines.extend([
            "- key 格式(#126 固定前缀): `large-json/<相对 data/ 的路径>.gz`(唯一完整副本, 增量复用,",
            "  内容未变 HEAD ETag 命中跳过 PUT)",
            "  - 例: `large-json/signal_kelly_trades.json.gz`",
            "  - 例: `large-json/signal_kelly_trades_parts/t2025.json.gz`",
            "- legacy 旧日期目录 `large-json/<YYYY-MM-DD>/...`(过渡期按天键快照)保留 7 天宽限期后自动清理;",
            "  固定前缀本身不滚动删(它是唯一副本, 删除=丢数据)。",
            "- 保留档位: 固定前缀永久(唯一副本, 不滚动删); legacy 旧日期目录 7 天宽限期后清理",
        ])
    lines.extend([
        "- 恢复: `bash scripts/restore-large-json.sh <文件名|--list|--date YYYY-MM-DD|--all> [--target <dir>]`",
        "  还原时先下同目录 `.tmp` 再原子覆盖, 覆盖前旧文件备份为 `<文件>.bak-<时间戳>`; 本清单",
        "  有 sha256 记录的会比对, 不匹配即中止(不改原文件)。默认还原目标 = 生产数据目录",
        "  `trade-data/data/`(`STATICDATA_REPO`/`--target` 可覆盖, 非默认目录会打醒目警告)。",
        "  (详见 `docs/backup-restore.md` 第八节)。",
        "- 相关脚本: `scripts/upload_r2.py`(上传) / `scripts/restore-large-json.sh`(恢复入口)。",
        "",
        "## 快照明细",
        "",
        "| 相对 data/ 路径 | 完整字节 | sha256 | 最新 R2 key | 保留档位 | 生成时间 |",
        "|---|---|---|---|---|---|",
    ])
    for relpath, size, sha, key in sorted(rows):
        lines.append(f"| {relpath} | {size} | {sha} | `{key}` | {tier} | {today_str} |")
    lines.append("")
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".md.tmp")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    os.replace(tmp, out)
    print(f"✓ manifest 已重写: {out}({len(rows)} 行)")


def cmd_upload_large_json():
    """大 JSON(staticdata 备份 git 排除对象)gzip 推 R2 私有桶 signal-backup2 large-json/ 前缀 + legacy 旧目录清理。

    背景(2026-09-25): staticdata 备份 git 仓库 7 个大 JSON(>20MB, 共~320MB)天天变天天进 delta,
    .git 膨胀到 3.3G, 9-25 首跑撞「变更总字节 >300MB」积压阈值跳过 commit。本命令 = 排除对象异地备份:
      - 对象清单 = scripts/large_json_excludes.py --print(.gitignore 受管区块单一源; 迁移后仍持续备份,
        git rm --cached 只移出 git 不动磁盘/R2)。
      - key 格式(#126, 2026-09-30 固定前缀): `large-json/<相对 data/ 的路径>.gz`(唯一完整副本)。
        增量复用: 同日多轮/跨天内容不变 → HEAD ETag 命中跳过 PUT, R2 长期保持完整快照, 不再按天
        翻滚归零; 逃生门 `R2_LARGE_JSON_DATE_PREFIX=1` 回旧 `large-json/<YYYY-MM-DD>/<路径>.gz`。
      - 幂等: s3_head 比对 ETag(单 PUT ETag=内容 md5; gzip.compress 必须显式 mtime=0——
        Python 3.11 默认 mtime=当前时间, 同内容每次 gzip 字节不同 ETag 永不相等, 幂等失效,
        2026-09-25 实测发现修复), 内容没变跳过 PUT 不重复上传。
      - 并行(#126): ThreadPoolExecutor 默认 8 线程(env R2_LARGE_JSON_WORKERS), 每线程独立
        keep-alive 连接——单线程 31663 文件 ~1.14s/文件 ≈10h 超预算(R2_LARGE_JSON_BUDGET=10800)
        每晚传不完发 severe 告警, 并行是唯一大杠杆(R2 官方 Limits 仅约束同 key 并发写 1/s)。
      - 清理 = _prune_large_json(legacy 按天旧目录 7 天宽限期后一次性清理; 固定前缀唯一副本不滚动删)。
      - 跑完自动重写 <staticdata仓库>/docs/large-json-backup-manifest.md(#115, 写 async/sync 提交的
        staticdata 仓库而非 trade 仓库, 否则没有任何环节提交它→trade 留永久 M 脏文件; 恢复侧
        restore-large-json.sh 已双路径兼容读旧+新)。
      - dry-run(2026-09-26 F1): `upload-large-json --dry-run`(或 async 侧 STATICDATA_BACKUP_SKIP_R2_UPLOAD=1)
        只打印将上传清单 + 将做的事,**不 PUT / 不 DELETE / 不重写 manifest / 不跑 _prune_large_json,
        且全程不接触 R2**(纯本地计算)——测试隔离钩子, 防集成测试污染生产桶(2026-09-26 实际事故)。
      - 本地快照增量(#149e, 2026-10-01): 逐文件 pre-PUT HEAD 比对(3.1 万跨境 HEAD 单段 26~105min,
        锁队列积压元凶)→ 状态文件本地判定。复刻 _incremental_upload 引擎模式: 状态清单
        data/.r2_large_json_state.json(结构 {version,updated_at,mode,bucket,count,files:{rel:{size,md5}},changed:[rel]},
        与数据同仓 untracked)+ .r2_large_json_uploading.marker(fail-closed)+ 原子写状态 + 首跑/损坏
        退化全量 + 周日强制全量 HEAD。平时增量: 本地 gzip md5 == 状态 md5 → 跳过(0 HEAD/0 PUT);
        变化 → 走原 HEAD 幂等 + PUT。--full(或 R2_LARGE_JSON_FORCE_FULL=1)手动强制全量 HEAD 校验防 drift。
        bucket 字段(#178): 记录状态所属桶; 读侧若与当前 BACKUP_BUCKET 不符 → 视同无状态退化全量
        (换桶后首个 large-json 轮自动全量回填, 根治「新桶实际不完整」的静默假完备窗口)。
    """
    import gzip
    import hashlib
    import subprocess
    import datetime as _dt
    dry_run = _DRY_RUN
    repo = _large_json_staticdata_repo()
    excludes = ROOT / "scripts" / "large_json_excludes.py"
    r = subprocess.run([sys.executable, str(excludes), "--print", "--repo", str(repo)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"✗ large_json_excludes.py --print 失败: {r.stderr[:500]}")
    entries = []  # (relpath 相对 data/, bytes)
    for line in r.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) == 2 and parts[1].isdigit():
            entries.append((parts[0], int(parts[1])))
    if not entries:
        print("✓ 无大 JSON 需备份(large-json 清单为空)")
        return
    today = _dt.datetime.now().strftime("%Y-%m-%d")
    # #126 固定前缀改造(2026-09-30): 默认 key = large-json/<rel>.gz(无日期), 增量复用——
    #   同日多轮/跨天内容不变 → HEAD ETag 命中跳过 PUT, R2 长期保持完整快照(不再按天翻滚归零,
    #   每晚 31663 文件串行 ~10h 超预算永传不完的根因之一)。
    #   逃生门: env R2_LARGE_JSON_DATE_PREFIX=1 → 回旧按天键生成行为(便于一键回退/临时对比)。
    date_prefix = os.environ.get("R2_LARGE_JSON_DATE_PREFIX", "") == "1"

    # #129 熔断/整体预算(2026-09-29): 弱网下逐文件最多 5×30s 超时, 3.2 万文件(fund_nav 26458 大头)可能跑
    # 10h+ 持 trade_deploy.lock → 阻塞生产 deploy(09-29 长跑事故, 见 docs/ops/129-staticdata-backup-r2-lock-and-fuse-20260929.md)。
    # 加两道闸: ①整体预算(默认 3h, env R2_LARGE_JSON_BUDGET) ②连续网络失败熔断(默认 30 次, env R2_LARGE_JSON_FAIL_LIMIT)。
    # 任一触发 → 放弃本轮, ok != len(entries) → 既有 exit 1 → heartbeat fail + severe 告警链路;
    # 数据已磁盘留档, 次日 rsync 全量追平 + HEAD ETag 幂等补传(灾备第1/2层不丢)。
    # #126 并行化(2026-09-30): keep-alive 已在用(瓶颈是串行不是握手), 改 ThreadPoolExecutor 并行
    #   (默认 8, env R2_LARGE_JSON_WORKERS), 每线程独立 keep-alive 连接(R2 官方 Limits 仅约束同 key
    #   并发写 1/s, 不同 key 并行无上限; with_lock 已保证 async 单实例)。预算/熔断计数改共享计数器
    #   (threading.Lock), 线程安全。
    try:
        _budget = float(os.environ.get("R2_LARGE_JSON_BUDGET") or "10800")
    except ValueError:
        _budget = 10800.0
    try:
        _fail_limit = int(os.environ.get("R2_LARGE_JSON_FAIL_LIMIT") or "30")
    except ValueError:
        _fail_limit = 30
    try:
        _workers = int(os.environ.get("R2_LARGE_JSON_WORKERS") or "8")
    except ValueError:
        _workers = 8
    _workers = max(1, min(_workers, 16))
    _start = time.monotonic()
    manifest_rows = []
    # 线程安全共享态: ok 计数 / 熔断连续失败数 / 停止标志(预算或熔断触发后停派新任务) / 行收集
    _shared = {"ok": 0, "fail_streak": 0, "stop": False, "lock": threading.Lock(), "rows": manifest_rows}

    def _mk_key(relpath):
        return f"large-json/{today}/{relpath}.gz" if date_prefix else f"large-json/{relpath}.gz"

    def _note_ok():
        with _shared["lock"]:
            _shared["ok"] += 1

    def _note_fail():
        with _shared["lock"]:
            _shared["fail_streak"] += 1
            return _shared["fail_streak"]

    def _reset_fail():
        with _shared["lock"]:
            _shared["fail_streak"] = 0

    def _add_row(relpath, size, raw, key):
        with _shared["lock"]:
            _shared["rows"].append((relpath, size, hashlib.sha256(raw).hexdigest(), key))

    def _upload_one(relpath, size):
        """单文件上传(并行 worker 执行)。返回 'ok'/'skip'/'fail'/'stop';'stop' = 预算/熔断触发, 不再派新任务。"""
        if _shared["stop"]:
            return "stop"
        # 整体预算(每文件开头查一次): 超预算 → 放弃本轮, 剩余走次日 rsync 全量追平 + 幂等补传。
        if time.monotonic() - _start > _budget:
            with _shared["lock"]:
                if not _shared["stop"]:
                    _shared["stop"] = True
            print(f"⚠ 整体预算耗尽(R2_LARGE_JSON_BUDGET={_budget:g}s), 剩余 {len(entries) - _shared['ok']} 未传, "
                  f"次日 rsync 全量追平后补传", file=sys.stderr)
            return "stop"
        src = repo / "data" / relpath
        if not src.is_file():
            print(f"⚠ 跳过(源不存在): data/{relpath}")
            return "skip"
        raw = src.read_bytes()
        payload = gzip.compress(raw, compresslevel=6, mtime=0)  # mtime=0 固定, 同内容同字节(幂等 ETag 前提)
        key = _mk_key(relpath)
        local_md5 = hashlib.md5(payload).hexdigest()
        if dry_run:
            # F1 dry-run: 只打印将上传清单, 不 PUT / 不 HEAD, 全程零 R2 接触。
            print(f"[dry-run] 将上传 {relpath} ({size // 1024 // 1024}MB -> "
                  f"{len(payload) // 1024 // 1024}MB gzip, md5={local_md5[:10]}…) -> {BACKUP_BUCKET}/{key}")
            _add_row(relpath, size, raw, key)
            _note_ok()
            return "ok"
        st, etag = s3_head(key, bucket=BACKUP_BUCKET, keep_alive=True)
        if st == 0 and etag is None:
            # HEAD 5 次重试耗尽最终网络失败(s3_head 契约返回 (0,None)): 计连续失败, 熔断判定。
            if _note_fail() >= _fail_limit:
                print(f"⚠ 连续 {_shared['fail_streak']} 次网络失败(≥R2_LARGE_JSON_FAIL_LIMIT={_fail_limit}), "
                      f"判定网络劣化, 放弃本轮", file=sys.stderr)
                with _shared["lock"]:
                    _shared["stop"] = True
                return "stop"
            # 低于熔断阈值: 降格为「当作不存在」继续走 PUT(2026-09-29 评审修正)——PUT 自带 5 次退避重试,
            # 瞬时 HEAD 失败网络恰好恢复时能自救成功, 不再无谓整轮 exit 1 制造告警噪音。
            st = 404
            etag = None
        if st == 200 and etag is not None and etag.strip('"') == local_md5:
            _reset_fail()
            print(f"✓ 已存在且内容未变, 跳过 PUT: {BACKUP_BUCKET}/{key}")
            _note_ok()
            # R2 已有同内容副本 = 真实成功, 进 manifest
            _add_row(relpath, size, raw, key)
            return "ok"
        # 存在但内容变了 / HEAD 非 200(404=不存在等) → 走 PUT; keep_alive 复用线程本地连接(省跨境握手)。
        try:
            status, data = s3_request("PUT", key, payload, bucket=BACKUP_BUCKET,
                                      content_type="application/gzip", keep_alive=True)
        except (ssl.SSLError, OSError, http.client.HTTPException) as e:
            # PUT 5 次重试耗尽仍网络异常(s3_request 契约: 最终失败抛异常): 计连续失败, 不崩整循环。
            print(f"✗ {relpath} 网络失败(重试耗尽): {type(e).__name__}: {e}", file=sys.stderr)
            if _note_fail() >= _fail_limit:
                print(f"⚠ 连续 {_shared['fail_streak']} 次网络失败(≥R2_LARGE_JSON_FAIL_LIMIT={_fail_limit}), "
                      f"判定网络劣化, 放弃本轮", file=sys.stderr)
                with _shared["lock"]:
                    _shared["stop"] = True
                return "stop"
            return "fail"
        if status == 200:
            _reset_fail()
            _note_ok()
            print(f"✓ {relpath} ({size // 1024 // 1024}MB -> {len(payload) // 1024 // 1024}MB gzip)"
                  f" -> {BACKUP_BUCKET}/{key}")
            _add_row(relpath, size, raw, key)
            return "ok"
        # 上传失败的行不得进 manifest(manifest 只能反映真实成功上传, 防机检误判已备份);
        # 失败详情走 stderr, 最终 ok != len(entries) 保持非 0 退出。
        print(f"✗ {relpath} status={status} {data.decode('utf-8', errors='replace')[:300]}",
              file=sys.stderr)
        if _note_fail() >= _fail_limit:
            print(f"⚠ 连续 {_shared['fail_streak']} 次网络失败(≥R2_LARGE_JSON_FAIL_LIMIT={_fail_limit}), "
                  f"判定网络劣化, 放弃本轮", file=sys.stderr)
            with _shared["lock"]:
                _shared["stop"] = True
            return "stop"
        return "fail"

    # ===== #149e 本地快照增量(2026-10-01): 复刻 _incremental_upload 状态文件模式 =====
    # 状态清单 data/.r2_large_json_state.json(与数据同仓, untracked 不进 git), 结构同引擎:
    #   {version, updated_at, mode, bucket, count, files:{rel:{size,md5}}, changed:[rel]}
    #   (bucket = 状态所属桶名, #178 换桶硬化用; 见读侧 bucket_mismatch 分支)
    # 指纹 = gzip payload 的 md5(上传内容即 gzip payload, R2 ETag 同口径)。
    # 跳过判据: 状态记录存在 + 本地 gzip md5 == 状态记录 md5 → 跳过(状态只在全部成功后原子写,
    #   「状态记录+md5 一致」可自证「上次上传成功时远端 HEAD 一致, 内容未变远端必仍在」)。
    # 首跑/状态损坏 → 退化全量; 周日强制全量 HEAD; --full / R2_LARGE_JSON_FORCE_FULL=1 手动全量
    #   校验(防状态与 R2 drift); marker fail-closed; 原子写状态(tmp+os.replace), 写失败 fail-loud。
    # 为什么不复用 _incremental_upload 函数: 清单来自 large_json_excludes.py --print 子进程(非 glob),
    # 上传 payload 需 gzip 变换(引擎 _upload_glob 传原始字节), 且有本通道独有预算/熔断/并行——状态
    # 文件命名/结构/原子写/marker/退化全量语义全部照抄引擎, 保持一致(verify-r2 对账同通道可读)。
    state_name = ".r2_large_json_state.json"
    state_path = STATIC_DIR.parent / "data" / state_name
    marker_path = state_path.with_name(".r2_large_json_uploading.marker")
    old_files = {}
    state_ok = False
    bucket_mismatch = False
    if state_path.exists():
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                st = json.load(f)
            if isinstance(st.get("files"), dict):
                # #178 换桶硬化(2026-10-05): 增量判据纯本地(不枚举任何桶), 若状态记录的桶与当前
                #   BACKUP_BUCKET 不符, 「state+md5 自证完备」在新桶并不成立(新桶实际缺这批对象)——
                #   视同无状态 → 退化全量, 换桶后首个 large-json 轮即自动全量回填(无需手动 --full)。
                #   老 state 无 bucket 字段(None)亦不匹配 → 正好触发切换回填。
                if st.get("bucket") == BACKUP_BUCKET:
                    old_files = st["files"]
                    state_ok = True
                else:
                    bucket_mismatch = True
                    print(f"⚠ 状态清单 bucket={st.get('bucket')!r} != 当前 BACKUP_BUCKET={BACKUP_BUCKET!r}, "
                          f"视同无状态退化全量(换桶回填, #178)")
        except (OSError, ValueError):
            print(f"⚠ 状态清单损坏/不可读({state_path}), 退化为全量")
    today_weekday = _dt.datetime.now().weekday()
    marker_stale = marker_path.exists()
    manual_full = ("--full" in sys.argv or os.environ.get("R2_LARGE_JSON_FORCE_FULL", "") == "1")
    force_full = (manual_full or (not state_ok) or marker_stale or today_weekday == 6)
    if marker_stale:
        mode = "上次上传中断强制全量(marker fail-closed)"
    elif today_weekday == 6 and state_ok:
        mode = "周日强制全量校验"
    elif bucket_mismatch:
        mode = "换桶退化全量(bucket 变更回填, #178)"
    elif not state_ok:
        mode = "首次/无状态退化全量"
    elif manual_full:
        mode = "--full 手动强制全量校验"
    else:
        mode = "增量"
    # 指纹扫描(纯本地, 零 R2 接触): 算本地 gzip md5(幂等前提 mtime=0), 判定 skip/changed
    skip_rels = []
    changed_rels = []
    missing_rels = []
    sigs = {}
    t_scan = time.time()
    for relpath, size in entries:
        src = repo / "data" / relpath
        if not src.is_file():
            # 源缺失不得静默(2026-10-01 独立审查 P2-1 补修)。新语义 vs 旧版:
            #   旧 _upload_one 对源缺失 return "skip"(不计 ok) → 整轮 sys.exit(1)(fail-loud);
            #   新版 = 零.星缺失逐条告警 + 汇总计数, 不阻断整轮(良性竞态如双进程并发/文件替换窗口
            #   不应打断整条灾备链), 但全量/批量异常缺失(见下方 abnormal 判定)升格非零退出——
            #   参照 #136 fail-loud 先例「数量异常 ⇒ 拒绝写」, sparse-checkout 配错/数据目录
            #   损坏/路径挂错都是真异常, 该喊就喊。缺失文件不进状态 files(无指纹可算),
            #   R2 侧旧副本保留不丢数据(唯一异地备份语义不破)。
            missing_rels.append(relpath)
            print(f"⚠ 源文件缺失(计入缺失计数): data/{relpath}", file=sys.stderr)
            continue
        raw = src.read_bytes()
        payload = gzip.compress(raw, compresslevel=6, mtime=0)
        md5 = hashlib.md5(payload).hexdigest()
        sigs[relpath] = {"size": size, "md5": md5}
        old = _norm_state_val(old_files.get(relpath))
        if (not force_full) and old[1] is not None and old[1] == md5:
            skip_rels.append(relpath)
            # skip = 远端已有同内容副本(状态自证), 真实成功, 进 manifest(与 _upload_one HEAD 命中进 manifest 同语义)
            _add_row(relpath, size, raw, _mk_key(relpath))
        else:
            changed_rels.append((relpath, size))
    missing_n = len(missing_rels)
    abnormal = missing_n > 0 and (
        missing_n == len(entries)                       # 全量缺失(必异常)
        or missing_n >= 50                              # 大批量缺失(绝对数)
        or (len(entries) >= 50 and missing_n >= len(entries) * 0.05)  # 非零.星缺失: ≥5% 才升格
    )
    print(f"[large-json] 模式={mode} 全集 {len(entries)} / 跳过 {len(skip_rels)} / 待传 {len(changed_rels)}"
          f" / 缺失 {missing_n}(指纹扫描 {time.time()-t_scan:.1f}s, 纯本地)")
    if abnormal:
        # 全量/批量源缺失 = 真异常(sparse-checkout 配错 / staticdata 路径挂错 / 目录级损坏):
        # fail-loud 升格非零退出, 不写 marker、不开始上传、不写状态(下轮仍会暴露)。
        sys.exit(f"✗ 源文件缺失异常({missing_n}/{len(entries)}), 疑似目录级损坏/路径配错, "
                 f"升格非零退出(fail-loud, 未上传未写状态)")
    # 上传开始标记(fail-closed, 2026-09-23 ①假成功根治语义同引擎): 上传中途被 kill 残留 →
    # 下轮 scan 发现强制全量; 正常结束(全成功写状态)后删除。dry-run 不写。
    if not dry_run and changed_rels:
        try:
            marker_path.parent.mkdir(parents=True, exist_ok=True)
            marker_path.write_text(time.strftime("%Y-%m-%dT%H:%M:%S") + f" pid={os.getpid()}", encoding="utf-8")
        except OSError as e:
            print(f"⚠ 上传标记写入失败({e})", file=sys.stderr)

    # 并行执行: 只传增量判定后的待传清单(changed_rels); 停止标志触发即不再派新任务;
    # shutdown(wait=True) 等全部已派任务落地。skip 文件 0 HEAD 0 PUT(内容未变, 远端必有)。
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=_workers) as _ex:
        _futures = []
        for relpath, size in sorted(changed_rels):
            if _shared["stop"]:
                break
            _futures.append((_ex.submit(_upload_one, relpath, size), relpath))
        for _fut, _rel in _futures:
            try:
                _fut.result()
            except Exception as e:
                print(f"✗ 上传线程异常 {_rel}: {type(e).__name__}: {e}", file=sys.stderr)
    ok = _shared["ok"]
    if dry_run:
        # F1 dry-run 收尾: 只打印「将做的事」, 不真跑 prune / 不重写 manifest。
        if date_prefix:
            print("[dry-run] 将运行 _prune_large_json(逃生门回旧分层保留: 日14天+周8周+月12月)")
        else:
            print("[dry-run] 将运行 _prune_large_json(旧日期目录 7 天宽限期后清理; 固定前缀唯一副本不滚动删)")
        print(f"[dry-run] 将重写 staticdata仓库/docs/large-json-backup-manifest.md(#115, {len(manifest_rows)} 行)")
        print(f"[dry-run] large-json 计划上传 {ok}/{len(changed_rels)} -> {BACKUP_BUCKET}/"
              f"{('large-json/' + today + '/') if date_prefix else 'large-json/'}(私有桶, 未执行)")
        return
    # 失败(ok < 待传): 不写新状态(保持旧状态 → 下次重传面更大, 宁多传不漏传), marker 残留
    # → 下轮 scan 强制全量重传(fail-closed, 与引擎同语义)。
    if ok != len(changed_rels):
        print(f"large-json 上传 {ok}/{len(changed_rels)} 失败(状态未更新, marker 残留 → 下轮强制全量)",
              file=sys.stderr)
        sys.exit(1)
    # 全部成功 → 原子写状态(tmp + os.replace)+ 删 marker。状态写失败必须 fail-loud(不许静默继续)。
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = state_path.with_name(state_path.name + ".tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump({
                "version": 1,
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "mode": mode,
                "count": len(sigs),
                "bucket": BACKUP_BUCKET,   # #178: 记录本条状态所属桶, 换桶时读侧判不符→退化全量回填
                "files": sigs,
                "changed": [rel for rel, _ in changed_rels],
            }, f, ensure_ascii=False, sort_keys=True)
        os.replace(tmp_path, state_path)
    except OSError as e:
        sys.exit(f"✗ 状态文件原子写失败({state_path}): {e}(fail-loud)")
    try:
        marker_path.unlink(missing_ok=True)
    except OSError:
        pass
    _prune_large_json()
    _write_large_json_manifest(manifest_rows, today, date_prefix=date_prefix)
    print(f"large-json 上传 {ok}/{len(changed_rels)} -> {BACKUP_BUCKET}/"
          f"{('large-json/' + today + '/') if date_prefix else 'large-json/'}(私有桶)")


# ---- verify-r2 通道登记表(2026-09-15, 层3 防漏传对账) ----
# 每通道: label / local_dir(可调用, 镜像 cmd_upload_* 的 ROOT 回退) / patterns / r2_prefix /
# state_name(读 changed 字段做平日增量对账; None=该通道上传命令不写增量状态, 平日靠
# 「全池抽样 + _record_standalone_keys 独立链台账」兜底) / exclude_fn(镜像各通道口径) /
# sample(平日抽样上限, None=全量; fund-nav 平日抽样 100, 周日全量)。
#
# ⚠️ 本清单是 R2 各前缀「能否被 verify-r2 对账」的唯一权威(#193, 2026-10-05)。凡在
#    cmd_upload_* 里出现的 r2_prefix 都必须在此有条目, 否则该前缀连周日全量都不对账
#    (且 _reconcilable_keys_for 会把这些 key 当死键过滤 → 独立链台账也救不了)。
#    新增/改动 upload 命令前缀时同步本清单(§22 同一事实多处副本一致性: 前缀全集还散在
#    r2_upload_async.sh 的 desc 清单 + 前端 app.js 的 /r2/<prefix>/ 消费 URL, 改前缀须三处一起)。
def _resolve_lab_dir():
    lab = STATIC_DIR / "data/lab"
    if not lab.exists() or not any(lab.glob("*.json")):
        lab = ROOT / "static-site" / "data" / "lab"
    return lab


def _resolve_trade_sim_html_dir():
    ts_dir = STATIC_DIR
    if not any(f.exists() for f in ts_dir.glob("trade_sim_*.html")):
        ts_dir = ROOT / "static-site"
    return ts_dir


def _resolve_trade_sim_json_dir():
    ts_dir = STATIC_DIR / "data/trade_sim"
    if not ts_dir.exists() or not any(ts_dir.glob("*.json")):
        ts_dir = ROOT / "static-site" / "data" / "trade_sim"
    return ts_dir


# ---- R2 对账通道清单(verify-r2 平日/周日对账 + 台账登记侧的唯一语义源) ----
# 每项: {label, local_dir, patterns, r2_prefix, state_name, [exclude_fn], [sample]}
#   state_name: 该通道上传命令写的增量状态文件(.r2_<ch>_state.json); 平日对账取其中 changed 字段。
#   **state_name=None**(#193 2026-10-05 起): 上传命令走 _upload_glob 不写增量状态 ⇒ 无 changed
#   语义 ⇒ 平日覆盖由「全池均匀抽样(100) + 独立链产物台账(.r2_standalone_keys.json)」承担,
#   文件数极少的通道(≤ 抽样数)等价于平日全覆盖; 周日全量不受影响。
# 一致性铁律(§22): 本清单必须与上传侧实参(r2_upload.py 各 cmd_upload_* / _upload_glob /
#   _incremental_upload 的 r2_prefix)双向对齐 —— 漏配 = 静默缺口(#193 事故形态)。
#   机检: scripts/check_r2_channel_coverage.py(AST 静态双向断言, 非空转, 可喂历史版本对照)。
_R2_CHANNELS = [
    # gzip=True(2026-12-04 R2 gzip 推广批1): lab 9 个 >5MB 回测全量片实测 gzip 后约 13%,
    # 整通道(65 文件 95MB)一轮省约 87MB。上传与 verify 同走 _channel_gzip_enabled("lab")。
    {"label": "lab", "local_dir": _resolve_lab_dir, "patterns": ["*.json"], "r2_prefix": "lab",
     "state_name": ".r2_lab_state.json", "gzip": True},
    # gzip=True(2026-12-03 G15): 两通道上传的是预压缩 gzip(CE:gzip), 对账口径必须按
    # 「压缩后字节」算 ETag/长度(否则周日全量对账会把每个对象判不一致→反复补传)。
    # 与 R2_TRADESIM_GZIP 总闸联动: 关开关时上传明文, 但这里仍按 gzip 算会误报。
    # 故对账时读同一判据: _channel_gzip_enabled(通道表 gzip 标记 × 开关)。
    {"label": "trade-sim", "local_dir": _resolve_trade_sim_html_dir, "patterns": ["trade_sim_*.html"],
     "r2_prefix": "trade_sim", "state_name": ".r2_trade_sim_html_state.json", "gzip": True},
    {"label": "trade-sim-json", "local_dir": _resolve_trade_sim_json_dir, "patterns": ["*.json"],
     "r2_prefix": "trade_sim_data", "state_name": ".r2_trade_sim_json_state.json", "gzip": True},
    {"label": "index", "local_dir": lambda: STATIC_DIR / "data/index", "patterns": ["*.json"],
     "r2_prefix": "index", "state_name": ".r2_index_state.json"},
    {"label": "etf-hist", "local_dir": lambda: STATIC_DIR / "data/etf", "patterns": ["*.json"],
     "r2_prefix": "etf", "state_name": ".r2_etf_hist_state.json"},
    {"label": "fund-nav", "local_dir": lambda: STATIC_DIR / "data/nav_bucket", "patterns": ["*.json"],
     "r2_prefix": "nav_bucket", "state_name": ".r2_fund_nav_state.json", "sample": 100},
    {"label": "accum-nav", "local_dir": lambda: STATIC_DIR / "data/accum_nav", "patterns": ["*.json"],
     "r2_prefix": "accum_nav", "state_name": ".r2_accum_nav_state.json"},
    {"label": "industry", "local_dir": lambda: STATIC_DIR / "data",
     "patterns": ["industry-all-indices/*", "industry-5y-indices/*", "industry-3y-indices/*", "industry-*.json"],
     "r2_prefix": "industry", "state_name": ".r2_industry_state.json"},
    {"label": "public-fund", "local_dir": lambda: STATIC_DIR / "data", "patterns": ["public_fund*.json"],
     "r2_prefix": "public_fund", "state_name": ".r2_public_fund_state.json"},
    # #193 (2026-10-05) 通道补齐: 二者此前不在本清单 ⇒ 连周日全量都不对账(fund_score 链每日
    # 活跃, 前端 app.js 以 /r2/fund_score/fund_score_top.json 作 fallback 数据源 = 用户可见)。
    # 上传命令走 _upload_glob(不写 .r2_*_state.json) ⇒ state_name=None, 平日靠全池抽样兜底
    # (文件数极少: fund_score 2 / offshore_fund 7 ⇒ 抽样 100 即全量)。r2_prefix 与 cmd_upload_*
    # 实参逐字一致(offshore_fund/fund_score), key = <prefix>/<name>.json 与上传侧同构造。
    {"label": "offshore-fund", "local_dir": lambda: STATIC_DIR / "data", "patterns": ["offshore_fund*.json"],
     "r2_prefix": "offshore_fund", "state_name": None},
    {"label": "fund-score", "local_dir": lambda: STATIC_DIR / "data", "patterns": ["fund_score*.json"],
     "r2_prefix": "fund_score", "state_name": None},
    {"label": "etf-score", "local_dir": lambda: STATIC_DIR / "data", "patterns": ["etf_score_list_*.json"],
     "r2_prefix": "data", "state_name": ".r2_etf_score_state.json"},
    # gzip=True(2026-12-04 R2 gzip 推广批1): NDO(次日开盘)通道 17 文件 92MB 实测 gzip 后约 15.7%
    # (按年分片, 深历史片跨天不变; 首轮迁移一次性重传)。
    {"label": "kelly-parts", "local_dir": lambda: STATIC_DIR / "data/signal_kelly_trades_parts", "patterns": ["*.json"],
     "r2_prefix": "data/signal_kelly_trades_parts", "state_name": ".r2_kelly_parts_state.json", "gzip": True},
    # gzip=True(2026-12-04 R2 gzip 推广批1): sdc 通道同规模同压缩率(97MB → 15.7%)。
    {"label": "kelly-parts-sdc", "local_dir": lambda: STATIC_DIR / "data/signal_kelly_trades_sdc_parts", "patterns": ["*.json"],
     "r2_prefix": "data/signal_kelly_trades_sdc_parts", "state_name": ".r2_kelly_sdc_state.json", "gzip": True},
    {"label": "kelly-snapshots", "local_dir": lambda: STATIC_DIR / "data/signal_kelly_snapshots", "patterns": ["*.json"],
     "r2_prefix": "data/signal_kelly_snapshots", "state_name": ".r2_kelly_snapshots_state.json"},
    {"label": "data-large", "local_dir": lambda: STATIC_DIR / "data", "patterns": ["*.json"],
     "r2_prefix": "data", "state_name": ".r2_data_large_state.json",
     "exclude_fn": lambda f: not _is_data_large_file(f)},
    {"label": "all-data", "local_dir": lambda: STATIC_DIR / "data", "patterns": ["*.json"],
     "r2_prefix": "data", "state_name": ".r2_all_data_state.json", "exclude_fn": _is_all_data_excluded},
    # #193 (2026-10-05) news_digest 归档通道: data/news_digest/<YYYY>/<date>.json + _index.json。
    # 归档是子目录/递归语义, all-data 的非递归 *.json glob 扫不到 ⇒ 此前无任何通道覆盖(#188 §12.4
    # 边界②)。此处用 patterns=["*.json","*/*.json"] 递归到「年目录一层」正好覆盖实际结构(年目录下
    # 即 .json, 无更深层), 不写成 ** 全局递归以免吞掉未来更深层子目录。上传走 fetch_news.py 的
    # upload-data-files(不写状态) ⇒ state_name=None; 归档不可变, 平日确定性覆盖由 _record_standalone_keys
    # 台账承担(该通道存在使 data/news_digest/... 键由「死键」变「可对账」, 登记即生效), 全池抽样兜底。
    {"label": "news-digest", "local_dir": lambda: STATIC_DIR / "data" / "news_digest",
     "patterns": ["*.json", "*/*.json"], "r2_prefix": "data/news_digest", "state_name": None},
]


def _channel_files(ch, local_dir=None):
    """按通道 glob/exclude 口径收集本地文件(与 cmd_verify_r2 内联收集逐字同源)。

    #188 P2-2(2026-10-05): verify-r2 对账与独立链产物登记共用本函数 —— 二者若各写一份,
    就会出现「登记进台账但平日对账永远扫不到」的死键(无通道 glob 覆盖的子目录键 / feed.xml),
    每天被判缺失 → 重复补传 + 告警噪音。非递归 glob 是其语义核心(递归会吞掉
    nav_bucket/etf/index/... 等子目录, 与各自通道双传), 故此处保持与对账侧一致的非递归;
    子目录语义通道(news-digest #193)以显式 patterns(如 "*/*.json")按需精确声明, 不放开全局递归。
    """
    if local_dir is None:
        local_dir = ch["local_dir"]()
    if not local_dir.exists():
        return []
    files = []
    for pat in ch["patterns"]:
        files.extend(local_dir.glob(pat))
    files = sorted(set(files))
    if ch.get("exclude_fn"):
        files = [f for f in files if not ch["exclude_fn"](f)]
    return [f for f in files if f.exists()]


def _channel_key(ch, f, local_dir) -> str:
    """通道内某本地文件对应的 R2 key(与上传/对账两侧同一构造: 前缀 + 相对路径)。"""
    return f"{ch['r2_prefix']}/{f.relative_to(local_dir)}"


def _reconcilable_keys_for(keys) -> set:
    """返回 keys 中「verify-r2 扫描实际能触及」的子集(登记侧唯一语义源)。

    #188 P2-2(2026-10-05): 台账只收本集合内的 key。只对「前缀可能覆盖这些 key」的通道
    做 glob(避免每次登记都扫 fund-nav 26000 项); 每个 key 与通道 key 逐位比较,
    无通道 glob 覆盖的子目录键 / feed.xml(非 .json)与通道 exclude_fn 排除的
    天然不在集合内 ⇒ registry 里不再有「永远对不上」的死键。
    (#193 2026-10-05 起 data/news_digest/... 由 news-digest 通道覆盖, 已属可对账集。)
    """
    keys = {str(k) for k in keys}
    out = set()
    for ch in _R2_CHANNELS:
        pfx = ch["r2_prefix"]
        if not any(k.startswith(pfx + "/") for k in keys):
            continue
        ld = ch["local_dir"]()
        for f in _channel_files(ch, ld):
            out.add(_channel_key(ch, f, ld))
    return keys & out


def _assert_no_double_upload(data_dir):
    """机检断言 all-data 文件集 ∩ data-large 文件集 = ∅(设计文档 §4 风险8 / §7 验收②)。"""
    large = set()
    small = set()
    for f in sorted(data_dir.glob("*.json")):
        if f.exists():
            if _is_data_large_file(f):
                large.add(f.name)
            if not _is_all_data_excluded(f):
                small.add(f.name)
    overlap = large & small
    if overlap:
        print(f"[verify-r2] ✗ 双传互斥断言 FAIL: {sorted(overlap)} 同时落入 data-large 与 all-data")
        return False
    print(f"[verify-r2] ✓ 双传互斥断言 PASS(data-large {len(large)} 文件 ∩ all-data {len(small)} 文件 = ∅)")
    return True


def _uniform_sample(files, n):
    """全量均匀抽样(2026-09-23 ②): 不用 mtime 取最新 —— 最新恰好与当日 changed 强相关,
    存量缺口(状态已记新指纹但 R2 旧/缺, 且不在最近 changed 里)按 mtime 永远查不到。
    files 已排序; 按均匀间隔取 n 个 + 末尾一个(防尾部遗漏), 保证全池范围覆盖近似均匀。
    文件数 < n 时全收。"""
    m = len(files)
    if m <= n:
        return list(files)
    k = m / float(n)
    idx = {int(i * k) for i in range(n)}
    idx.add(m - 1)
    return [files[i] for i in sorted(idx)]


def _verify_r2_notification_handled(result) -> bool:
    """仅完整渠道结果中的成功送达或成功入摘要允许占窗。"""
    channels = ("email", "telegram", "feishu")
    return (isinstance(result, dict)
            and all(isinstance(result.get(ch), bool) for ch in channels)
            and any(result.get(ch) is True for ch in (*channels, "digested")))


def _fund_nav_primary_ran_today() -> bool:
    """#394 P2(2026-12-17): fund-nav 正主上传链(upload_fund_nav)当日是否已成功跑过。

    背景(12-15 诊断报告 P2): verify-r2 排在正主上传链之前跑(如 16:32 deploy 段 vs
    正主 18:00/21:39)时, nav_bucket 本地已被公募日更重写而 R2 仍是前夜版 —— 这是
    时窗错位的结构性滞后, 不是故障, 却把 fund-nav 抽样 100 个全算成 mismatch,
    每周贡献 2~3 条 verify_r2_mass_mismatch 噪声告警。

    判据(可观测、可反查): fund-nav 通道增量状态文件 .r2_fund_nav_state.json 的
    updated_at 字段(上传引擎每轮收尾写, 与 verify 同机同时区=云上 Asia/Shanghai)
    日期 == 今天 ⇒ 正主已跑 ⇒ 之后 mismatch 属真故障候选, 照常计数告警;
    日期 < 今天 ⇒ 未跑 ⇒ 时窗错位, mismatch 只补传不计数。
    文件缺失/无字段/格式异常 ⇒ True(fail-open: 无法判定时保持旧告警行为,
    宁多报不弄瞎真故障判别维度, memory: alert-denoise-keep-fault-discriminator;
    stderr 打一行可反查的判定失败原因)。
    """
    path = STATIC_DIR.parent / "data" / ".r2_fund_nav_state.json"
    try:
        with open(path, "r", encoding="utf-8") as f:
            st = json.load(f)
        ts = str(st.get("updated_at") or "")
        if len(ts) < 10:
            raise ValueError(f"updated_at 缺失/过短: {ts!r}")
        # 与上传引擎写 updated_at 的 time.strftime 同源同机, 直接本地时区日期比对
        return ts[:10] == time.strftime("%Y-%m-%d")
    except Exception as e:
        print(f"[verify-r2] fund-nav 正主已跑判定失败(fail-open 照常计数): "
              f"{type(e).__name__}: {e}", file=sys.stderr, flush=True)
        return True


# #408(2026-12-22): all-data 通道里由 update_lab.sh 重写的文件(受 lab 正主门控约束的子集)。
# 顶层 4 个 lab_*.json(lab_ablation/lab_cost_compare/lab_param_scan/lab_short_symmetry)已是
# #397 独立链 per-key 门控对象(12-21 实发被正确拦下 4 个), 不放进来 —— 防双层门控叠加
# 削弱 #397 的 >72h 升级判据(正主链真死时按台账照报, 不被 lab 门控压掉)。
_LAB_GATE_ALL_DATA_FILES = frozenset({"trade_sim_indices.json"})


def _lab_regen_done_today() -> bool:
    """#408(2026-12-22): lab 正主重算链 update_lab.sh 当日是否已完成(时窗门控判据)。

    背景(12-21 RCA, docs/ops/overfit-fail-rca-20261221.md §二): r2_upload_async 平日增量
    verify 与 update_lab.sh 19:00 重算竞态 —— verify 比对时本地已被 update_lab 重写而 R2
    仍旧版; lab 族(lab / trade-sim-json 通道 + all-data 的 trade_sim_indices.json)不在
    #397 独立链登记表 ⇒ 全量计数, 12-07/12-14/12-21 三连周一实发 verify_r2_mass_mismatch
    周频误报(12-21 实发 158>50; 补传后 R2==本地逐位一致 = 纯时窗错位噪声, 无真故障)。

    判据(可观测、可反查): update_lab.sh 自身日志的收尾行。日志名
    data/logs/update_lab_YYYYMMDD_HHMM.log(脚本启动时打 stamp, 与 verify 同机同时区同一棵
    数据树 —— 2026-12-22 云上只读实测 /home/ubuntu/code/trade-data/data/logs/), 收尾行
    `=== update_lab.sh 结束 ... ===`(含「结束（非交易日）」「结束（超时放弃）」变体, 均
    代表本轮已收尾、本地文件不再变动; 12-21 实测形态 `=== update_lab.sh 结束
    2026-12-21 19:15:24 耗时 924s（15min）===`)。取**文件名日期==今天**的最新一本判定
    (脚本 flock 互斥保证同时只有一本在写; 当日多本 = force 手动补跑 + timer, 以最新为
    准, 防「早跑已完成、晚跑在进行中」被误判已完成):
      最新日志含收尾行 ⇒ 当日已完成 ⇒ 之后 mismatch = 真故障候选, 照计照报;
      最新日志无收尾行 ⇒ 正在跑(19:00~完成窗口, 12-21 实测 19:00~19:15) ⇒ 时窗错位;
      无今日日志       ⇒ 当日未启动(19:00 前 / 周末 19:00 前) ⇒ 时窗错位;
      两种时窗错位均只补传不计数(自动补传/漂移防护自愈机制不变)。
    不选其他信号的理由(2026-12-22 判据调研, 云上只读实测):
      · .r2_lab_state.json updated_at —— 会被 r2_upload_async.sh upload-lab(17:50 链)每日
        刷新, 无法区分「update_lab 跑过」与「async 链上传了旧文件」—— 19:04 竞态窗口内
        该值恰好恒为今日 ⇒ 门控在最需要的时点失效;
      · systemd unit 真值(unit_truth / trade-lab-auto.service ExecMainExitTimestamp)——
        只见 timer 触发不见手动 force 补跑(bash scripts/update_lab.sh force), 手动补跑后
        上传失败的真故障会被静默;
      · lab 产物 mtime —— 只证明「写到哪个文件」, 不证明「本轮重算整体完成」。
    update_lab 链真死(连续未完成/未启动)由监控层兜底(trade-lab-auto timer Result!=success
    → check_failed_units / schedule_monitor), 不靠本门控; 其内部各步上传失败另有
    update_lab_r2_upload_fail / update_lab_tradesim_r2_fail 等专属 severe 告警 —— 本门控
    只消灭时窗噪声, 不收窄这些真故障判别维度。
    日志目录缺失 / 最新日志读失败 ⇒ True(fail-open: 无法判定时保持旧告警行为, 宁多报
    不弄瞎真故障判别维度, memory: alert-denoise-keep-fault-discriminator; stderr 留一行
    可反查的判定失败原因)。
    """
    log_dir = STATIC_DIR.parent / "data" / "logs"
    if not log_dir.exists():
        print(f"[verify-r2] lab 正主(update_lab)日志目录缺失({log_dir}), "
              f"fail-open 照常计数(#408)", file=sys.stderr, flush=True)
        return True
    prefix = "update_lab_" + time.strftime("%Y%m%d") + "_"
    try:
        logs = sorted(log_dir.glob(prefix + "*.log"))
        if not logs:
            return False  # 当日未启动(19:00 前): 本地未重写, mismatch 只能来自更早轮次
        latest = logs[-1]
        with open(latest, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith("=== update_lab.sh 结束"):
                    return True
        return False  # 最新日志无收尾行 = 正在跑(重算中: 本地已动, R2 未跟)
    except Exception as e:
        print(f"[verify-r2] lab 正主(update_lab)当日完成判定失败(fail-open 照常计数): "
              f"{type(e).__name__}: {e}", file=sys.stderr, flush=True)
        return True


# #397(2026-12-19): 独立链时窗门控升级阈值 —— 台账 per-key ts 距今超过该时长仍 mismatch
# ⇒ 照报(防「链真死被门控静默」)。依据(12-18 调研报告 §四): 周末正常空窗最长 = 周五
# 20:35 盘后轮 → 周一 09:25 首轮 ≈ 61h(OnCalendar 定义; 节假日本地生成端同样停更 ⇒
# 本地==R2 不 mismatch, 不误触发), 72h = 61h + 11h 裕量; 低于 72h(如 48h)会把周末
# 正常空窗误判成故障。intraday 僵死类故障会在第 3 天被此判据抓到。
_STANDALONE_GATE_ESCALATION_HOURS = 72


def _standalone_primary_uploaded_today(key, ledger, now=None) -> bool:
    """#397(2026-12-19): 独立链产物 key 的正主上传链当日是否已成功上传(时窗门控, 方案 A')。

    背景(12-18 调研报告): verify-r2 排在独立链正主上传之前跑(00:47/02:15 凌晨轮 vs 正主
    08:00/18:10/20:35/22:55 等)时, 本地已被生成端重写而 R2 仍是前轮版 —— 时窗错位的结构性
    滞后被算成「独立链产物脱节」, 12 月实发 4 条误报(2 直发 + 2 摘要)。门控只消灭该时窗噪声。

    判据(可观测、可反查): 台账 per-key ts = `_record_standalone_keys` 每次成功上传刷新的
    「最后成功上传时刻」, 实测与 16 条链排期逐条吻合(调研报告 §三) ⇒ ts 日期==今天 即
    「正主当日已成功上传」。与 fund-nav 门控(_fund_nav_primary_ran_today)同款 fail-open
    设计: 一切判定异常分支返回 True(照报), 宁多报不弄瞎真故障判别维度
    (memory: alert-denoise-keep-fault-discriminator); 台账缺失/损坏另有
    verify_r2_standalone_ledger_gap 告警兜底, 不静默。

      ts 日期 == 今天        → True(正主当日已跑; 此后仍 mismatch = 真故障候选, 照计照报);
      ts 距今 > 72h(阈值见上) → True(升级判据: 正主链≥72h 未成功上传, 照报防链真死被静默);
      其余(ts 日期 < 今天)   → False(时窗错位: mismatch 只补传不计数不记名);
      key 不在台账 / ts 缺失或不可解析 / ts 在未来(时钟回拨) → True(fail-open, stderr 留一行可反查)。

    返修 F1(2026-12-19, reviewer FAIL 报告): 原实现无时区归一 —— 生产 _now() 返回
    Asia/Shanghai 的 aware datetime, 而台账 ts 经 _parse_standalone_ts 恒 naive ⇒
    `when > now` / `now - when` 直接 TypeError, 打瘫整轮 verify-r2(含自愈补传)。
    修法 = 抄同文件 _standalone_entry_active 的既有归一写法(when/now 两侧对齐) +
    整体 try/except→True 兜底(与 #394 前例同款 fail-open, 异常放行不阻断主流程)。
    _parse_standalone_ts 的 epoch 分支(fromtimestamp)与 _legacy_ledger_ts 的
    mtime→localtime 产物同为 naive, 由本函数的归一一并覆盖。
    """
    try:
        ts = ledger.get(key)
        if ts is None:
            print(f"[verify-r2] {key}: 台账无该 key 上传时刻, fail-open 照报(#397)",
                  file=sys.stderr, flush=True)
            return True
        when = _parse_standalone_ts(ts)
        if when is None:
            print(f"[verify-r2] {key}: 台账 ts 不可解析({ts!r}), fail-open 照报(#397)",
                  file=sys.stderr, flush=True)
            return True
        now = now or _now()
        # 时区归一(返修 F1, 与 _standalone_entry_active 同款): 台账 ts 恒 naive, 而
        # _now() 生产态为 aware ⇒ 直接比较/相减会 TypeError, 统一按对侧时区解释。
        if when.tzinfo is None and now.tzinfo is not None:
            when = when.replace(tzinfo=now.tzinfo)
        elif when.tzinfo is not None and now.tzinfo is None:
            now = now.replace(tzinfo=when.tzinfo)
        if when.strftime("%Y-%m-%d") == now.strftime("%Y-%m-%d") or when > now:
            return True
        age = now - when
        if age >= datetime.timedelta(hours=_STANDALONE_GATE_ESCALATION_HOURS):
            print(f"[verify-r2] {key}: 正主上传链已 {int(age.total_seconds() // 3600)}h 未成功上传"
                  f"(≥{_STANDALONE_GATE_ESCALATION_HOURS}h 升级判据), 照报(#397)",
                  file=sys.stderr, flush=True)
            return True
        return False
    except Exception as exc:  # noqa: BLE001 - fail-open 兜底(#394 同款), 异常放行不吞真故障
        print(f"[verify-r2] {key}: 时窗门控判定异常({exc!r}), fail-open 照报(#397 返修)",
              file=sys.stderr, flush=True)
        return True


def cmd_verify_r2():
    """verify-r2 周期全量对账(层3 防漏传机检, 设计文档 §3.4)。

    周日(weekday==6)全量对账: 每通道 HEAD 每个本地文件的 R2 key, ETag != 本地整文件 md5
    或 404(本地有 R2 无)→ 自动补传(_upload_glob only_files + 层2 ETag 对账)。R2 有本地无
    → 不删(残留无害; list-type-2 单页 1000 上限且残留无害, 不做 LIST 枚举孤儿 key)。
    平日只对账当日增量通道的 key 清单(读状态文件 changed 字段, 秒级; fund-nav 抽样 100)。
    补传失败 → exit 1 → deploy.sh R2_FAIL 收尾 notify(层4 告警链)。
    另含双传互斥断言(data-large ∩ all-data = ∅)。
    """
    from r2_safe_write import SafeWriter, protected as _protected_key
    from concurrent.futures import ThreadPoolExecutor, as_completed
    today_weekday = datetime.date.today().weekday()
    full = today_weekday == 6
    print(f"[verify-r2] 模式={'周日全量对账' if full else '平日增量对账'}")

    if not _assert_no_double_upload(STATIC_DIR / "data"):
        print("[verify-r2] ✗ 双传互斥断言 FAIL → 中止(exit 1), 走 deploy.sh R2_FAIL 收尾 notify")
        sys.exit(1)

    repaired_total = 0
    repair_failed = []
    repaired_names = []          # #188: 补传涉及的文件名清单(现只打计数→落文件名, 便于反查是谁)
    post_repair_residual = []   # #462: 补传后复验仍不一致的 key(label/rel), 轮末告警
    stale_standalone_names = []  # #188: 独立链产物中发现 R2 脱节的文件名(层4 外围告警用)
    stale_standalone_bytes = 0   # 2026-10-11 降噪②: 上述脱节文件合计字节(规模阈值判据用)
    gated_standalone_names = []  # #397: 独立链时窗错位对象(正主当日未跑, 只补传不计数不记名)
    lab_regen_pending = None    # #408: update_lab 当日未完成(懒求值一次, lab 族通道首个 mismatch 时算)
    total_mismatch_found = 0  # export-guard L6: 对账发现的不一致/缺失 key 总数(跨通道累计)
    # #188 P2-1(2026-10-05): 读一次独立链产物台账(全通道同一份); 非 ok 状态收尾告警。
    # 2026-10-11 hotfix: full(周日)模式也读 —— full 下 to_check 已是全池, 台账不参与「扩覆盖面」,
    #   但参与「独立链产物脱节」告警记名(stale_standalone_names: 某排期上传链连续失败、靠周日
    #   全量兜底补传时必须发声)。缺台账在 full 模式不降级覆盖面, 故 warn=not full(full 不打
    #   「平日退回旧行为」误导文案)。
    #   台账 missing/corrupt 的「平日覆盖退化」告警语义仅针对平日增量模式 → full 不置 ledger_state,
    #   避免周日误报(下方 ledger_state in (missing, corrupt) 分支)。
    # #397(2026-12-19): 改调 _load_standalone_ledger 拿 dict{key: ts} —— 时窗门控
    # (_standalone_primary_uploaded_today)需要 per-key「最后成功上传时刻」; keys 集合语义
    # 不变(台账全部 key, 不做过期过滤, 覆盖面只增不减)。
    standalone_ledger, _ledger_state, _ledger_migrated = _load_standalone_ledger(warn=not full)
    standalone_keys = set(standalone_ledger)
    ledger_state = None if full else _ledger_state

    for ch in _R2_CHANNELS:
        label = ch["label"]
        local_dir = ch["local_dir"]()
        r2_prefix = ch["r2_prefix"]
        if not local_dir.exists():
            print(f"[verify-r2] {label}: 本地目录不存在 {local_dir}, 跳过")
            continue
        # 收集本地文件(glob + exclude_fn + broken 过滤, 与引擎同口径; #188 与登记侧共用 _channel_files)
        files = _channel_files(ch, local_dir)
        if not files:
            continue

        # #188 (2026-10-05): 独立上传链产物(不经 deploy 通道状态, 由 _record_standalone_keys
        # 登记)与模式无关地判定本通道子集。s06 20:35 / nextday_plan / daily_brief / intraday 等走
        # upload-data-files, 天然不在 changed 字段里。
        # · 平日: 纳入 to_check(不受抽样上限截断), 让这些产物的存量缺口平日常态被对账(旧实现
        #   只能靠全池抽样撞运气, 要等周日全量兜 —— 事故: s06 kelly_mode_s06_state.json R2 停
        #   09-24 版 6 天, 本地天天新鲜)。
        # · full(周日): to_check 已含全池, 此处仅用于下方「独立链产物脱节」告警记名(必须两种模式
        #   都定义 —— 2026-10-11 hotfix: 原实现只在 else 分支赋值, full 模式 L3730 无条件引用 →
        #   UnboundLocalError, 周日全量对账崩溃、自动补传不执行)。
        standalone_files = [
            f for f in files
            if f"{r2_prefix}/{str(f.relative_to(local_dir))}" in standalone_keys
        ]

        if full:
            to_check = files
        else:
            # 平日: 当日增量 key(状态文件 changed 字段) + 全池均匀小抽样兜底。
            # 2026-09-23 ②根治: 单一 changed 盲区查不到「状态假成功」存量缺口(状态文件已记录
            # 新指纹但 R2 实际旧/缺, 该 key 不在 recent changed 里 → never 对账直到周日)。
            # 全池均匀取 ~20 个 key(不限 mtime), 让旧 key 也被覆盖; sample 上限口径保留。
            # #193 (2026-10-05): state_name=None 的通道(上传命令走 _upload_glob, 不写增量状态)
            # 无 changed 语义 ⇒ changed 恒空, 平日覆盖由「全池抽样 + 独立链台账」(下方)承担。
            state_name = ch.get("state_name")
            changed_rels = set()
            unverified_rels = set()   # #462: 上轮 PUT 后 HEAD 未确认的 key, 平日无条件并入对账
            if state_name:
                state_path = STATIC_DIR.parent / "data" / state_name
                if state_path.exists():
                    try:
                        with open(state_path, "r", encoding="utf-8") as f:
                            st = json.load(f)
                        changed_rels = set(st.get("changed") or [])
                        if isinstance(st.get("unverified_rounds"), dict):
                            unverified_rels = set(st["unverified_rounds"])
                    except (OSError, ValueError):
                        changed_rels = set()
                        unverified_rels = set()
            to_check = [f for f in files if str(f.relative_to(local_dir)) in (changed_rels | unverified_rels)]
            # export-guard L6 (2026-10-03): 平日抽样 20 -> 100, 兜「本地没变但 R2 被外部覆盖」存量缺口
            # (事故报告 §8b: 平日抽样 20 兜不住 482/44 大批残留)。
            sample_n = 100
            sampled = _uniform_sample(files, sample_n)
            if sampled:
                print(f"[verify-r2] {label}: 平日增量 {len(to_check)} 个 + 独立链产物 "
                      f"{len(standalone_files)} 个 + 全池抽样 {len(sampled)} 个")
            if unverified_rels:
                print(f"[verify-r2] {label}: 其中 {len(unverified_rels)} 个为上轮 unverified"
                      f"(PUT 后 HEAD 未确认), 平日无条件对账(#462)", flush=True)
            to_check = sorted(set(to_check) | set(sampled))
            if ch.get("sample") and len(to_check) > ch["sample"]:
                to_check = to_check[:ch["sample"]]
            # #188: 独立链产物是「必须对账」的确定性对象, 不因抽样上限被截断
            if standalone_files:
                to_check = sorted(set(to_check) | set(standalone_files))
        if not to_check:
            print(f"[verify-r2] {label}: 无需对账 key, 跳过")
            continue

        # 按通道判定存储编码(与上传侧同源 = 通道表 gzip 标记 × 总闸); 明文通道恒 False。
        ch_gzip = _channel_gzip_enabled(ch["label"])

        def _check(f):
            rel = str(f.relative_to(local_dir))
            key = f"{r2_prefix}/{rel}"
            try:
                if ch_gzip:
                    stored = _gzip_bytes(f.read_bytes())
                    local_md5 = hashlib.md5(stored).hexdigest()
                    local_size = len(stored)
                else:
                    local_md5 = _file_md5(f)
                    local_size = f.stat().st_size
            except OSError:
                return f, True  # 本地读失败, 视为一致跳过(不判失败)
            # keep_alive 连接复用(2026-09-21 R2 根治): 全量对账 ~3万 HEAD 每线程复用一个连接,
            # 省跨境握手(~1s/次)。multipart 大文件(>100MB)ETag=分片组合 non-md5, 改「存在 +
            # Content-Length==本地大小」判定(ETag 对账仅适用单 PUT 小文件)。
            if _protected_key(key):
                obj = SafeWriter(globals()).get(key)
                return f, bool(obj and hashlib.sha256(obj[0]).hexdigest() == hashlib.sha256(f.read_bytes()).hexdigest())
            if local_size > _MULTIPART_THRESHOLD:
                _st, _etag, clen = s3_head(key, keep_alive=True, with_len=True)
                ok = (_st == 200 and clen is not None and int(clen) == local_size)
            else:
                _st, etag = s3_head(key, keep_alive=True)
                ok = etag is not None and etag.strip('"') == local_md5
            return f, ok

        mismatches = []
        ch_checked = 0
        last_pct_log = 0
        # 2026-10-05 看门狗 #174 停滞判据配套: 全量通道(如 fund-nav 26000+ key HEAD)可能单通道
        # 跑 5 分钟以上, 若中间零日志会被「停滞判据无输出」判死 —— 每 100 个打印一次进度,
        # 日志持续滚动, 健康工作不被误杀。
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(_check, f) for f in to_check]
            for fut in as_completed(futures):
                f, ok = fut.result()
                ch_checked += 1
                if ch_checked - last_pct_log >= 100 or ch_checked == len(to_check):
                    last_pct_log = ch_checked
                    print(f"[verify-r2] {label}: 对账 {ch_checked}/{len(to_check)}", flush=True)
                if not ok:
                    mismatches.append(f)
        if mismatches:
            mm_rels = sorted(str(f.relative_to(local_dir)) for f in mismatches)
            # #397(2026-12-19) 方案 A': 独立链产物 per-key 时窗门控 —— 按台账 per-key ts 判
            # 「正主上传链当日已成功上传」(判据详见 _standalone_primary_uploaded_today)。
            # 未跑(ts 日期<今天)的 standalone mismatch = 时窗错位, 只补传: 不计入
            # total_mismatch_found(即不计入 mass_mismatch 判据)、不记名 stale_standalone_names
            # (「连续多轮」语义收窄为真故障, 时窗错位不攒轮次); 已跑仍 mismatch / ts>72h
            # 升级 / 台账异常 fail-open ⇒ 照计照报, 真故障判别维度零收窄。
            _std_set = {str(f.relative_to(local_dir)) for f in standalone_files}
            _gate_gated = [n for n in mm_rels if n in _std_set
                           and not _standalone_primary_uploaded_today(
                               f"{r2_prefix}/{n}", standalone_ledger)]
            _gated_set = set(_gate_gated)
            # #408(2026-12-22): lab 通道正主时窗门控 —— update_lab.sh 当日未完成/正在跑
            # (19:00~完成, 12-21 实测 19:00~19:15)时, lab 族 mismatch = 重算竞态时窗错位,
            # 只补传不计数(自愈补传照做, 同 #394/#397 家族)。范围: lab / trade-sim-json 整通道
            # + all-data 的 trade_sim_indices.json(顶层 4 个 lab_*.json 归 #397 独立链门控,
            # 不重复覆盖, 防削弱其 >72h 升级判据); 已被 #397 压掉的不再重复扣(_gated_set 排除)。
            # 正主当日已完成 ⇒ 照计照报(真故障判别维度零收窄); 判定失败 fail-open 照计
            # (判据与理由见 _lab_regen_done_today docstring)。
            _lab_gated = []
            if label in ("lab", "trade-sim-json", "all-data"):
                if lab_regen_pending is None:
                    lab_regen_pending = not _lab_regen_done_today()
                if lab_regen_pending:
                    if label == "all-data":
                        _lab_gated = [n for n in mm_rels
                                      if n in _LAB_GATE_ALL_DATA_FILES and n not in _gated_set]
                    else:
                        _lab_gated = [n for n in mm_rels if n not in _gated_set]
            # #394 P2(2026-12-17): fund-nav 时窗错位门控 —— 正主上传链(18:00/21:39)当日
            # 未跑时, nav_bucket 本地已重写而 R2 仍旧版 = 结构性滞后非故障。自动补传照做
            # (漂移防护/自愈机制不变, R2 很快跟上), 但 mismatch 不计入 total_mismatch_found
            # (即不计入 mass_mismatch 告警判据)—— 只消灭时窗错位噪声; 正主当日已跑后仍
            # mismatch = 真故障, 走 else 照常计数照常告警。判定失败 fail-open(见函数 docstring)。
            # (与 #397 独立链门控正交: fund-nav 前缀 nav_bucket/ 不在 data/ 台账 key 内。)
            if label == "fund-nav" and not _fund_nav_primary_ran_today():
                print(f"[verify-r2] fund-nav: 正主上传链当日未跑(.r2_fund_nav_state.json "
                      f"updated_at 非今日), {len(mismatches)} 个时窗错位 mismatch 仅补传"
                      f"不计数(#394 P2)", flush=True)
            else:
                total_mismatch_found += len(mismatches) - len(_gate_gated) - len(_lab_gated)
            # #188(2026-10-05) 修法②: 落文件名(旧实现只打计数「发现 N 个」查不出是谁)
            print(f"[verify-r2] {label}: 发现 {len(mismatches)} 个不一致/缺失 key(共查 {ch_checked}), 自动补传: "
                  f"{_fmt_name_list(mm_rels)}")
            if _gate_gated:
                # #397 透明段(调研报告 §五.6): 让「为什么计数比发现数少」可反查, 不留口径疑惑
                print(f"[verify-r2] {label}: 其中 {len(_gate_gated)} 个为独立链时窗错位"
                      f"(正主当日未跑, 已补传不计数不记名): {_fmt_name_list(_gate_gated)}(#397)",
                      flush=True)
                gated_standalone_names.extend(f"{r2_prefix}/{n}" for n in _gate_gated)
            if _lab_gated:
                # #408 透明段(同 #397 先例): 让「为什么计数比发现数少」可反查, 不留口径疑惑
                print(f"[verify-r2] {label}: 其中 {len(_lab_gated)} 个为 lab 正主时窗错位"
                      f"(update_lab 当日未完成/正在跑, 已补传不计数): "
                      f"{_fmt_name_list(_lab_gated)}(#408)", flush=True)
            # #188: 独立链产物里出现脱节 → 记名, 收尾走层4 外围告警(与链路解耦, 防「告警与链路同亡」)
            # #397: 门控 False(时窗错位)的不记名; 补传 _upload_glob(下方)不动 —— 自愈链不变
            stale_here = [n for n in mm_rels if n in _std_set and n not in _gated_set]
            if stale_here:
                stale_standalone_names.extend(f"{r2_prefix}/{n}" for n in stale_here)
                # 2026-10-11 降噪②: 累加脱节文件字节(规模阈值判据; stat 失败按 0 计不阻断)
                _mm_by_name = {str(f.relative_to(local_dir)): f for f in mismatches}
                for _n in stale_here:
                    try:
                        stale_standalone_bytes += _mm_by_name[_n].stat().st_size
                    except (OSError, KeyError):
                        pass
            ok, total, failed_rels, _ = _upload_glob(
                local_dir, ch["patterns"], r2_prefix, only_files=mismatches, verify_etag=True,
                gzip_compress=ch_gzip)
            repaired_total += ok
            if ok != total:
                repair_failed.extend(f"{label}/{r}" for r in failed_rels)
            # ---- #462 修②(2026-12-29, RCA §3.2): 补传后复验 ----
            # 12-28 铁证: 20:50 verify 补传对 158078 未生效, 但补传后无复验 ⇒ 无人知晓,
            # 拖到 21:30 轮全量才修。补传 PUT 200 ≠ 落地(与修①同根因: 网关/通道侧假成功,
            # 且 verify-r2 不写通道 state, unverified 名单兜不住这里) ⇒ 补传完整成功
            # (ok==total>0)时复用 _check 再 HEAD 对账一轮; 残留差异记名, 轮末发一条告警
            # (dedup 6h)。部分失败/零补传不复验(已有 repair_failed → FAILED_FILES 硬失败链,
            # 复验只针对「自称成功」的补传 —— 那才是假成功藏身处)。不改变 exit code。
            if total > 0 and ok == total:
                _residual = []
                with ThreadPoolExecutor(max_workers=8) as _pool2:
                    for _fut in as_completed([_pool2.submit(_check, f) for f in mismatches]):
                        _f, _ok = _fut.result()
                        if not _ok:
                            _residual.append(_f)
                if _residual:
                    _res_names = sorted(str(f.relative_to(local_dir)) for f in _residual)
                    post_repair_residual.extend(f"{label}/{r}" for r in _res_names)
                    print(f"[verify-r2] {label}: 补传后复验仍有 {len(_res_names)} 个不一致"
                          f"(疑似上传未生效, #462): {_fmt_name_list(_res_names)}",
                          file=sys.stderr, flush=True)
            repaired_names.extend(f"{r2_prefix}/{str(f.relative_to(local_dir))}" for f in mismatches)
        else:
            print(f"[verify-r2] {label}: 共查 {ch_checked} key 全部一致 ✓")

    if repair_failed:
        print(f"FAILED_FILES: {', '.join(repair_failed)}")
        sys.exit(1)

    # ---- export-guard L6 (2026-10-03): 对账发现大量不一致 → 大量不一致告警 ----
    # 平日发现 >50 个不一致 key = 强信号「R2 与本地指纹脱节」(事故报告 Q7 建议 7)。
    # #462 修④(2026-12-29, RCA §3.4): 标题去「异源覆盖」—— 12-28 实测根因是 PUT 假成功
    # (上传未生效), 旧标题误导排查方向; 改为中性事实描述。dedup key/台账键不动(告警
    # 域连续性)。周日全量对账是设计内兜底, 若 >50 也提示(措辞标注可忽略场景), 不阻断。
    if total_mismatch_found > 50:
        print(f"[verify-r2] ⚠ 本轮待核查 {total_mismatch_found} 个 key(阈值 50)，具体原因和覆盖来源待验。",
              file=sys.stderr)
        try:
            sys.path.insert(0, str(ROOT / "scripts"))
            import notify  # noqa: E402
            _dedup_key = "verify_r2_mass_mismatch"
            # #321 D-2(2026-10-28): 去重窗 21600(6h) → 86400(24h)。实测真实重复间隔
            # 6h05m~10h09m(10-26 17:19→23:24 = 6h05m; 10-27 07:23→17:32 = 10h09m),
            # 6h 窗每次都刚好过期 ⇒ 每次照发 ⇒ 被尺子记成 repeat(实测 3~4 条/天)。
            # 24h 窗: 首报/超 24h 照发(必达不变), 窗口内不再重复。回退=改回 21600。
            if not notify.check_dedup(_dedup_key, 86400):
                _notify_result = notify.send(
                    "[告警] verify-r2 大量不一致(R2 内容与本地指纹不一致, 疑似上传未生效)",
                    f"本轮模式={'周日全量对账' if full else '平日增量/抽样对账'}。\n"
                    f"本轮待核查 {total_mismatch_found} 个 key(阈值 50)，"
                    f"按现有补传流程成功 {repaired_total} 个。\n"
                    f"待核查项合计可能包含对象缺失、ETag/长度不同或 HEAD 未取得有效结果；"
                    f"当前未按原因拆分，不能把总数当作已确认缺失数。\n"
                    f"覆盖来源待验，尚不能确认异源覆盖或某个写入者；"
                    f"请结合本轮逐 key 对账、产物版本和写入记录排查。",
                    from_prefix="[告警]",
                    # 批次3-C(2026-10-28): 台账键 = 本条 dedup key(可读可反查; 签名恒稳定)。
                    ledger_key=_dedup_key,
                )
                if _verify_r2_notification_handled(_notify_result):
                    notify.update_dedup(_dedup_key)
        except Exception as _e:
            print(f"⚠ notify 告警发送失败(不阻塞): {_e}")

    # ---- #462 修②(2026-12-29, RCA §3.2): 补传后复验残留 → 立即告警 ----
    # 补传 PUT 200 之后复验(_check)仍不一致 = 补传未生效(RCA: 12-28 158078 拖 40min 才被
    # 下一轮全量发现)。旧链对这种情况零发声。此处一条告警(dedup 6h)列出全部残留 key,
    # 人工排查不必等下一轮。不改变 exit code。
    if post_repair_residual:
        print(f"[verify-r2] ⚠ 补传后复验残留 {len(post_repair_residual)} 个(疑似上传未生效, #462)",
              file=sys.stderr)
        try:
            sys.path.insert(0, str(ROOT / "scripts"))
            import notify  # noqa: E402
            _dedup_key = "verify_r2_post_repair_residual"
            if not notify.check_dedup(_dedup_key, 21600):
                _notify_result = notify.send(
                    "[告警] verify-r2 补传后仍有不一致(疑似上传未生效)",
                    f"verify-r2 本轮自动补传后复验, 以下 {len(post_repair_residual)} 个 key 仍与"
                    f"本地指纹不一致(补传 PUT 后 HEAD 仍对不上):\n"
                    f"{_fmt_name_list(post_repair_residual)}。\n"
                    f"疑似上传未生效(与 12-28 R2 通道 RCA 同型, 见 docs/ops/r2-channel-rca-20261229.md);"
                    f"也可能为对账通道抖动。残留 key 的写入路径不受本命令影响, 下轮对账会再次"
                    f"补传+复验; 若多轮持续出现请人工排查上传链路。",
                    from_prefix="[告警]",
                    ledger_key=_dedup_key,
                )
                if _verify_r2_notification_handled(_notify_result):
                    notify.update_dedup(_dedup_key)
        except Exception as _e:
            print(f"⚠ notify 告警发送失败(不阻塞): {_e}")

    # ---- #188 (2026-10-05): 独立链产物脱节 → 层4 外围告警(与 s06 链解耦) ----
    # 定位: 修法③「被杀兜底」的外半边。s06_snapshot.sh 内的 notify 在链被 systemd 杀时永不
    # 触达(告警与链路同亡); verify-r2 跑在 deploy 链上、由云上独立 timer 驱动, 与 s06 链无
    # 进程依赖 ⇒ 它发现独立链产物(如 kelly_mode_s06_state.json)与 R2 脱节时必须发声:
    # 「某条排期上传链已连续失败/被截断, 靠我这次全池兜底才补上」。dedup 6h 防轰炸。
    if stale_standalone_names:
        # 2026-10-11 降噪②: 规模/轮次判据 —— 正常小规模偶发补传 ⇒ 仅日志; 超常/连续多轮 ⇒ 照常告警。
        # #397 透明段(调研报告 §五.6): 告警正文注明本轮另有几个时窗错位对象被门控压掉,
        # 防「为什么只剩 1 个也报警/不报警」的口径疑惑; 仅日志场景同样在 stderr 留一行可反查。
        if gated_standalone_names:
            print(f"[verify-r2] ℹ 另有 {len(gated_standalone_names)} 个独立链对象为时窗错位"
                  f"(正主当日未跑, 已补传不计数不记名): {_fmt_name_list(gated_standalone_names)}"
                  f"(#397)", file=sys.stderr, flush=True)
        _stale_now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _stale_count = len(stale_standalone_names)
        _stale_consecutive = _compute_stale_consecutive_rounds(
            _stale_now_str, _stale_count, stale_standalone_bytes)
        _oversized = (_stale_count >= _STALE_ALERT_COUNT_THRESHOLD
                      or stale_standalone_bytes >= _STALE_ALERT_BYTES_THRESHOLD)
        _repeated = _stale_consecutive >= _STALE_ALERT_CONSECUTIVE_THRESHOLD
        print(f"[verify-r2] ⚠ 独立链产物与 R2 脱节: {_fmt_name_list(stale_standalone_names)} "
              f"(本轮 {_stale_count} 个/{stale_standalone_bytes} 字节, 连续第 {_stale_consecutive} 轮)",
              file=sys.stderr)
        if not (_oversized or _repeated):
            print(f"[verify-r2]   规模与轮次均未达告警阈值"
                  f"(阈值: 文件数≥{_STALE_ALERT_COUNT_THRESHOLD} 或 字节≥{_STALE_ALERT_BYTES_THRESHOLD} "
                  f"或 连续≥{_STALE_ALERT_CONSECUTIVE_THRESHOLD}轮) → 仅日志, 不告警(正常偶发补传)", flush=True)
        else:
            _reason = ("单轮规模超常" if _oversized else "连续多轮脱节")
            print(f"[verify-r2]   {_reason} ⇒ 照常告警", flush=True)
            try:
                sys.path.insert(0, str(ROOT / "scripts"))
                import notify  # noqa: E402
                _dedup_key = "verify_r2_standalone_stale"
                # #321 D-2(2026-10-28): 同上一处, 21600(6h) → 86400(24h)。依据=实测重复间隔
                # 6h05m~10h09m 恰好跨过 6h 窗; 24h 窗保住首报必达、压掉窗口内重复。
                if not notify.check_dedup(_dedup_key, 86400):
                    _notify_result = notify.send(
                        "[告警] 独立上传链产物与 R2 脱节(verify-r2 兜底补传)",
                        f"verify-r2 本轮以下独立登记对象待核查（可能为缺失、内容差异或 HEAD 未取得有效结果）："
                        f"{_fmt_name_list(stale_standalone_names)}；本轮全通道补传成功 {repaired_total} 个。\n"
                        f"本轮规模: {_stale_count} 个文件/{stale_standalone_bytes} 字节, "
                        f"连续第 {_stale_consecutive} 轮脱节; 触发判据={_reason}"
                        f"(阈值: 文件数≥{_STALE_ALERT_COUNT_THRESHOLD} 或 字节≥{_STALE_ALERT_BYTES_THRESHOLD} "
                        f"或 连续≥{_STALE_ALERT_CONSECUTIVE_THRESHOLD}轮)。"
                        + (f"另有 {len(gated_standalone_names)} 个独立链对象为时窗错位"
                           f"(正主当日未跑, 已补传不计数不记名, #397): "
                           f"{_fmt_name_list(gated_standalone_names)}。\n" if gated_standalone_names else "")
                        + f"【注】正常小规模偶发补传已降级为仅日志, 本条出现即说明规模/轮次偏离常态。\n"
                        f"本条对象仅来自本轮实际对账清单，不能用固定示例池代替。\n"
                        f"上述补传成功数为本轮全通道合计，不表示这些对象的生成/上传源头已恢复。\n"
                        f"对象来源、生成版本与持续脱节原因待核；"
                        f"当前结果不能证明属于设计内无需处置，也不能确定是哪条生成/上传链失败。"
                        f"请按本轮对象清单核对任务日志、产物版本及写入记录；"
                        f"连续 {_stale_consecutive} 轮仍需排查，补传不替代源头修复。",
                        from_prefix="[告警]",
                        # 批次3-C(2026-10-28): 同上, 台账键 = dedup key。
                        ledger_key=_dedup_key,
                    )
                    if _verify_r2_notification_handled(_notify_result):
                        notify.update_dedup(_dedup_key)
            except Exception as _e:
                print(f"⚠ notify 告警发送失败(不阻塞): {_e}")
    else:
        _reset_stale_state_if_clean()

    # ---- #188 P2-1 (2026-10-05): 独立链产物台账丢失/损坏/为空 → 显式告警(不静默绿) ----
    # 台账缺失 = 平日对账覆盖静默退化为空集(退回抽样+周日), 而这一退化的「受益者」正是
    # 我们最需要盯的存量缺口族 —— 必须让「台账丢了」发声。dedup 24h; 冷启动(首次尚无任一
    # 独立链产物上传成功)会命中一次, 告警正文已注明可忽略。
    if ledger_state in (_LEDGER_MISSING, _LEDGER_CORRUPT):
        try:
            sys.path.insert(0, str(ROOT / "scripts"))
            import notify  # noqa: E402
            _dk = "verify_r2_standalone_ledger_gap"
            if not notify.check_dedup(_dk, 86400):
                _notify_result = notify.send(
                    "[告警] 独立链产物对账台账缺失/损坏(平日对账退化为空集)",
                    f"verify-r2 平日读独立链产物台账 {_standalone_keys_path()} 失败(state={ledger_state}), "
                    f"本次对账退回旧行为(仅抽样 + 周日全量), 「独立上传链产物」的平日覆盖暂时失效。\n"
                    f"含义: s06/intraday/nextday_plan/daily_brief 等脱离 deploy 通道状态的产物, "
                    f"其 R2 存量缺口本要靠该台账平日兜底, 台账丢失期间只能等周日全量。\n"
                    f"处置: 台账应由各独立链每次上传成功自动重建(数小时内自愈); 若次日仍告警, "
                    f"查 REPO/data/.r2_standalone_keys.json 是否被清理/权限异常。\n"
                    f"(若为首次冷启动——今天尚无任一独立链产物上传成功——可忽略本条。)",
                    from_prefix="[告警]",
                    # 批次3-C(2026-10-28): 同一 verify-r2 族统一传台账键(三类告警点一致)。
                    ledger_key=_dk,
                )
                if _verify_r2_notification_handled(_notify_result):
                    notify.update_dedup(_dk)
        except Exception as _e:
            print(f"⚠ notify 告警发送失败(不阻塞): {_e}")

    if repaired_names:
        print(f"[verify-r2] ✓ 对账完成, 自动补传 {repaired_total} 个; 涉及文件名: {_fmt_name_list(repaired_names)}")
    else:
        print(f"[verify-r2] ✓ 对账完成, 自动补传 {repaired_total} 个")


_LIGHT_CHECK_SAMPLE = 20  # 轻量对账每通道抽查文件数(decline 快速降噪, 不全量扫描)


def _light_check_single_file(r2_key, local_path, tag, gzip_compress=False):
    """单个本地文件 ↔ R2 key 轻量比对。multipart 大文件按「存在+Content-Length==本地大小」,
    否则按 ETag==本地 md5。返回 (ok, why)。
    gzip_compress=True(2026-12-03 G15) ⇒ 对照的是压缩后字节的 md5/长度(与上传侧一致)。"""
    try:
        if gzip_compress:
            stored = _gzip_bytes(local_path.read_bytes())
            sz = len(stored)
            md5 = hashlib.md5(stored).hexdigest()
        else:
            sz = local_path.stat().st_size
            md5 = hashlib.md5(local_path.read_bytes()).hexdigest()
    except OSError as e:
        return False, f"{tag} 本地读失败({type(e).__name__}: {e})"
    if sz > _MULTIPART_THRESHOLD:
        _st, _etag, clen = s3_head(r2_key, keep_alive=True, with_len=True)
        ok = (_st == 200 and clen is not None and int(clen) == sz)
        return ok, f"{tag} status={_st} clen={clen} local={sz}"
    _st, etag = s3_head(r2_key, keep_alive=True)
    ok = (_st == 200 and etag is not None and etag.strip('"') == md5)
    return ok, f"{tag} status={_st} etag={etag} md5={md5}"


def _light_check_channel(ch, label):
    """单通道轻量对账: 取本地最新 _LIGHT_CHECK_SAMPLE 个文件, 逐个 HEAD 抽查 R2 一致性。"""
    local_dir = ch["local_dir"]()
    if not local_dir.exists():
        return True, "本地目录不存在, 跳过"
    files = []
    for pat in ch["patterns"]:
        files.extend(local_dir.glob(pat))
    files = sorted(set(files))
    if ch.get("exclude_fn"):
        files = [f for f in files if not ch["exclude_fn"](f)]
    files = [f for f in files if f.exists()]
    if not files:
        return True, "无本地文件, 跳过"
    # 全池均匀抽样(2026-09-23 ②): 不再只抽「最新 mtime」—— 最新文件恰好是当日增量相关,
    # 查不到「状态假成功」存量缺口(状态已记新指纹但 R2 旧/缺, 且该 key 不在 recent changed)。
    # 均匀抽全池样本让旧 key 也被覆盖。
    sample = _uniform_sample(files, _LIGHT_CHECK_SAMPLE)
    ch_gzip = _channel_gzip_enabled(ch["label"])
    bad = []
    for f in sample:
        rel = str(f.relative_to(local_dir))
        key = f"{ch['r2_prefix']}/{rel}"
        ok, why = _light_check_single_file(key, f, f"{label}/{rel}", gzip_compress=ch_gzip)
        if not ok:
            bad.append(why)
    if bad:
        return False, "; ".join(bad[:5])
    return True, f"抽查 {len(sample)} 个最新文件全部一致"


def cmd_verify_channels(desc_list):
    """deploy.sh 收尾降噪: 对 R2_FAIL 通道做轻量对账(2026-09-21 R2 根治)。

    告警噪音真相=看门狗超时 kill(数据已传完), 非上传失败。对失败通道抽查最近上传的
    关键文件 R2 HEAD(ETag/Content-Length vs 本地 md5/size), 全部一致 → exit 0
    (deploy.sh 改普通日志不告警); 任一缺失/不一致 → exit 1(照常告警, 保住「真缺文件」场景)。
    通道名 = deploy.sh R2_FAIL 里的 desc: "upload-<label>" 映射 _R2_CHANNELS;
    "upload-feed" 抽查 data/feed.xml; "verify-r2" 本身即对账命令超时, 不做降级(保守保留告警)。
    """
    if not desc_list:
        sys.exit(1)
    # D-1 返修(2026-09-21 reviewer): verify-r2 失败意味着「层3 对账未完成」, 缺口无法用轻量抽查兜底。
    # 只要 desc_list 含 verify-r2 就整体 exit 1 保守保留告警——即使同批有 upload-* 通道轻量对账通过,
    # 也不允许用它把 verify-r2 未完成的对账缺口静默。(原实现把 verify-r2 当未知通道 continue,
    # 会走到 checked_any/bad 判定, 若同批 upload 通道全通过 → exit 0 → deploy.sh 抑制告警 → 静默缺口。)
    if "verify-r2" in desc_list:
        print("LIGHT_CHECK_PENDING: verify-r2 本轮对账未完成；缺失/内容差异及覆盖来源均待验，未确认缺口。")
        sys.exit(1)
    # 2026-10-05 #177 解静音: 看门狗「force_full + 超时 kill」的通道本轮从未真正完成上传
    # (PUT 未执行, marker 残留 → 下轮强制全量 → 死循环), 轻量对账 20/通道≈1.2% 兜不住
    # 「下一交易日 export 出新内容后 R2 静默陈旧」—— 降噪必须保留真故障判别维度
    # (memory alert-denoise-keep-fault-discriminator), 被 kill 通道单独保留告警, 不适用静音。
    # 由 r2_upload_async.sh run_r2_upload 在 kill 时写入环境变量 R2_KILLED(空格分隔通道名)。
    killed = set((os.environ.get("R2_KILLED") or "").split())
    bad = []
    checked_any = False
    for desc in desc_list:
        if desc in killed:
            print(f"通道 {desc} 本轮被看门狗超时 kill，上传进程未正常完成, "
                  f"不适用轻量对账静音, 对象状态待验，保留告警", file=sys.stderr)
            bad.append(f"{desc}: 超时 kill，数据状态待验，需人工核对 R2 对象")
            continue
        if desc == "upload-feed":
            ok, why = _light_check_single_file("data/feed.xml", STATIC_DIR / "data" / "feed.xml", "feed.xml")
            checked_any = True
            if not ok:
                bad.append(why)
            continue
        if not desc.startswith("upload-"):
            continue  # verify-r2/purge-low-freq 等不下探(保守保留告警)
        label = desc[len("upload-"):]
        ch = next((c for c in _R2_CHANNELS if c["label"] == label), None)
        if ch is None:
            continue
        ok, why = _light_check_channel(ch, label)
        checked_any = True
        if not ok:
            bad.append(why)
    if not checked_any:
        # 全部通道都跳过(如仅 verify-r2), 保守保留告警, 不降级。
        print("LIGHT_CHECK_PENDING: 本轮未完成任何有效轻量对账；对象状态待验，未确认缺口。")
        sys.exit(1)
    if bad:
        # bad=<n>(2026-12-04): 供包装层把「对账缺口条数」写进聚合 critical 正文(只加数字, 不改判据)。
        print(f"LIGHT_CHECK_FAILED: bad={len(bad)} {'; '.join(bad)}")
        sys.exit(1)
    print("轻量对账通过: 失败通道 R2 数据完整, 降级为普通日志不告警")
    sys.exit(0)


def _html_escape_text(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _load_channel_fail_records(path):
    """读 R2_CHANNEL_FAIL_RECORD(JSONL) → 记录 dict 列表。坏行跳过并打 stderr(不静默吞)。"""
    rows = []
    if not path:
        return rows
    p = Path(path)
    if not p.exists():
        return rows
    for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            row = json.loads(raw)
        except Exception:
            print(f"⚠ 无法解析 R2 通道失败记录行(已跳过): {raw[:120]}", file=sys.stderr)
            continue
        if isinstance(row, dict) and row.get("channel"):
            rows.append(row)
    return rows


def cmd_channel_fail_report(args):
    """把延后记录(JSONL)聚合成可读摘要(2026-12-04, 配对 _record_channel_fail)。

    用法: upload_r2.py channel-fail-report <record_path> [--format text|html] [--expect <desc...>]
      --expect: 包装层本轮 R2_FAIL 的通道 desc; 用于点名「有失败但无记录」的通道
                (被看门狗 kill / 前置检查退出 / 未走到通道告警点), 防这些通道在聚合正文里消失。
    同通道多行记录 = 同轮多次尝试, 取**最后一次**并在摘要里标尝试次数; 计数各自取最后一次。
    本命令只做「记录→摘要」, 判定走不走 critical 仍由包装层(finalize_verify)负责。
    """
    path = args[0] if args else ""
    fmt = "text"
    expect = []
    i = 1
    while i < len(args):
        a = args[i]
        if a == "--format" and i + 1 < len(args):
            fmt = args[i + 1]
            i += 2
        elif a == "--expect":
            expect = list(args[i + 1:])
            break
        else:
            i += 1
    fmt = "html" if fmt == "html" else "text"

    rows = _load_channel_fail_records(path)
    groups, order = {}, []
    for row in rows:
        label = str(row.get("channel"))
        if label not in groups:
            groups[label] = []
            order.append(label)
        groups[label].append(row)

    def _failed_count(r):
        """失败文件数单一口径: 优先记录里的 failed 字段, 缺失退文件清单长度。

        (2026-12-04 返修 F1: 旧文案把 ok(成功数)当失败数与明细矛盾; 头部/明细统一走本函数。)
        """
        n = r.get("failed")
        if isinstance(n, int) and n >= 0:
            return n
        return len(r.get("files") or [])

    lines = []
    total_failed = sum(_failed_count(g[-1]) for g in groups.values())
    # 不打印记录文件路径: 该文件是本轮临时文件, 实例退出即删(§25), 指向已删除路径反而误导。
    lines.append(f"通道失败记录: {len(groups)} 个通道, {total_failed} 个文件失败")
    for label in order:
        g = groups[label]
        r = g[-1]
        files = [str(x) for x in (r.get("files") or [])]
        sample = ", ".join(files[:8])
        if len(files) > 8:
            sample += f" ...(共 {len(files)} 个)"
        line = (f"- {label}(命令 {r.get('cmd', '?')}, R2 前缀 {r.get('prefix', '?')}/): "
                f"失败 {_failed_count(r)} 个文件(成功 {r.get('ok', '?')}/{r.get('total', '?')})")
        if files:
            line += f"; 失败文件: {sample}"
        if len(g) > 1:
            line += f"; 本轮尝试 {len(g)} 次(取最后一次)"
        lines.append(line)

    missing = []
    for desc in expect:
        guessed = _R2_DESC_TO_CHANNEL.get(desc, desc[len("upload-"):] if desc.startswith("upload-") else desc)
        if guessed not in groups:
            missing.append(desc)
    # verify-r2 是「对账命令本身」, 本来就不写通道失败记录 —— 别把「进程被 kill/前置退出」套到它头上。
    verify_missing = [d for d in missing if d == "verify-r2"]
    other_missing = [d for d in missing if d != "verify-r2"]
    if verify_missing:
        lines.append("verify-r2 本轮对账未完成(该命令本身不做通道级失败记录): 缺口状态以 verify-channels 输出为准")
    if other_missing:
        lines.append("无本轮通道失败记录(可能已在对账通过后清空 / 进程被看门狗 kill / 前置检查退出 / "
                     "未走到通道告警点, 对象状态以对账为准): " + ", ".join(other_missing))

    if fmt == "html":
        print("<br>".join(_html_escape_text(line) for line in lines))
    else:
        print("\n".join(lines))
    return 0


# --skip-if-locked 拿不到锁时的哨兵返回值(区别于正常持锁 fd 与 None=锁不可用)。
_SKIP_R2_LOCKED = object()

# ---- A 方案(2026-10-23, 止血): upload-data-files 小载荷走独立小锁, 不排全局长队 ----
# 依据(docs/ops/r2-lock-plan-20261023.md §2.1): nextday 的三个小文件合计 121,870B、真实上传 <1s,
# 却排在单次持锁 1420–2575s 的 data-large 后面 ⇒ 480s 内层窗口数学上必输(10-20/10-22 exit 1)。
# 全局锁的设计目的是「防跨境带宽互抢」, 121KB 相对 279MB 可忽略 ⇒ 小载荷不需要这把锁的主要保护。
# 路由规则写死为纯函数(可单测, 不碰网络):
#   cmd != upload-data-files                    → 全局锁(原行为, 其余命令一字不动)
#   任一文件命中 _is_data_large_file            → 全局锁(**硬闸门**: 该判据 = data-large 的取件
#                                                范围, 命中就可能与 data-large 同 key, 必须退回串行)
#   文件总字节 > R2_SMALL_CHANNEL_MAX_BYTES     → 全局锁(默认 8MB; 阈值只决定走哪把锁, 不影响正确性)
#   否则                                        → 小锁(所有小载荷共用 = 彼此仍互斥, 相对顺序同现状)
# 回滚 = 一行 env: R2_SMALL_CHANNEL=0 ⇒ 恒全局锁, 回到改动前, 不用回滚代码。
# 路径/域名一律取 r2_lock_paths.py(单一事实源), 这里只保留既有名字供单测与审计按源码形状断言。
_GLOBAL_LOCK_PATH_DEFAULT = _rlp.GLOBAL_DEFAULT
_SMALL_LOCK_PATH_DEFAULT = _rlp.SMALL_DEFAULT
_GLOBAL_LOCK_PATH_ENV = _rlp.GLOBAL_ENV           # 既有 env(默认路径见上; 保持原样)
_SMALL_LOCK_PATH_ENV = _rlp.SMALL_ENV             # 小锁路径(单测/演练用它把两个路径都指向 /tmp 测试文件)
_SMALL_CHANNEL_MAX_BYTES_ENV = "R2_SMALL_CHANNEL_MAX_BYTES"
_SMALL_CHANNEL_MAX_BYTES_DEFAULT = 8 * 1024 * 1024   # 8MB(方案 §2.2.1 定的默认值, 不许另定)
_SMALL_CHANNEL_SWITCH_ENV = "R2_SMALL_CHANNEL"       # 0 = 关闭小锁通道(回滚开关)

# ---- 按产物域分锁(2026-10-28, #268 后续单) ----
# 背景: 全局单锁下夜间二十几个任务排队, 10-27 实测 S06 等锁 870s 被自身 900s 上限杀掉, 最长等锁
# 3990s。产物域之间对象 key 不相交(勘察表见 docs/ops/r2-lock-domains-20261028.md), 因此可让
# 不同域并行, 同域仍逐条串行。
# 安全模型(向后兼容第一):
#   - 声明了域(env R2_UPLOAD_LOCK_DOMAIN)的写者: 持「域锁 EX」+「全局锁 SH」屏障;
#   - 未声明域的写者: 仍持「全局锁 EX」(逐字保持改动前行为) ⇒ 会挡下所有域写者,
#     漏改一个调用方的后果是「它继续全局串行」, 绝不会变成无锁并发;
#   - upload-data-files 小载荷通道(2026-10-23 A 方案)保持独立小锁, 不进域(既有例外, 见文档)。
# 域锁路径 = 全局锁路径同目录派生: /tmp/trade_r2_upload.lock → /tmp/trade_r2_upload_<domain>.lock
_LOCK_DOMAIN_ENV = "R2_UPLOAD_LOCK_DOMAIN"
_LOCK_DOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
# 域写者持有的全局 SH 屏障 fd(主 fd → 屏障 fd); 进程退出由内核自动释放。
# 单测里显式关闭时用 _release_r2_upload_lock 一并释放(防同进程后续用例被自己的屏障挡住)。
_BARRIER_FDS = {}
_R2_LOCK_OBSERVATIONS = {}


def _r2_lock_event(fd, event, reason=""):
    """只记录本进程实际 flock 状态；不输出 argv/env，不推测其他 PID 的持锁。"""
    state = _R2_LOCK_OBSERVATIONS.get(fd)
    if state is None:
        return
    now = time.monotonic()
    acquired = state.get("acquired_mono")
    waiting = state.get("wait_started_mono")
    work = state.get("work_started_mono")
    row = {k: state[k] for k in ("path", "stage", "mode", "domain", "pid", "command")}
    row.update(event=event, reason=reason,
               utc=datetime.datetime.now(datetime.timezone.utc).isoformat(), monotonic=round(now, 6),
               wait_seconds=round((acquired if acquired is not None else now) - waiting, 6)
               if waiting is not None else 0.0,
               held_seconds=round(now - acquired, 6) if acquired is not None else 0.0,
               work_seconds=round(now - work, 6) if work is not None else 0.0)
    if event == "release_unobserved":
        row.update(held_seconds=None, work_seconds=None)  # 直接 close 的实际时点未知
    try:
        print("R2_LOCK: " + json.dumps(row, ensure_ascii=False), file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass  # 日志出口失败不改变互斥或释放


def _r2_lock_close(fd, reason):
    state = _R2_LOCK_OBSERVATIONS.get(fd)
    if state and state.get("identity") is not None:
        try:
            stat = os.fstat(fd)
            same = (stat.st_dev, stat.st_ino) == state["identity"]
        except OSError:
            same = False
        if not same:
            # 兼容既有直接 close(fd) 调用者：不关闭已复用的无关 fd，也不伪造释放时点。
            _r2_lock_event(fd, "release_unobserved", "descriptor_closed_or_reused")
            _R2_LOCK_OBSERVATIONS.pop(fd, None)
            return
    try:
        os.close(fd)
    except OSError:
        _r2_lock_event(fd, "release_failed", reason)
    else:
        _r2_lock_event(fd, "released" if state and state.get("acquired_mono") is not None
                       else "closed_unacquired", reason)
    finally:
        _R2_LOCK_OBSERVATIONS.pop(fd, None)


def _r2_lock_release_at_exit():
    # 正常返回、SystemExit、未捕获 Python 异常都会经过 atexit；SIGKILL 无法执行日志。
    for fd in list(_R2_LOCK_OBSERVATIONS):
        if fd in _R2_LOCK_OBSERVATIONS:
            _r2_lock_close(fd, "process_exit")
    _BARRIER_FDS.clear()


import atexit as _r2_lock_atexit
_r2_lock_atexit.register(_r2_lock_release_at_exit)


def _lock_domain():
    """读 env R2_UPLOAD_LOCK_DOMAIN; 空/形状非法/未登记白名单 → 返回 None 并 WARN 回落全局锁。

    白名单(2026-10-28 返工,R3): 只校验形状不够 —— 打错成一个**合法的**别的域名会自建一把
    新锁, 与真正的同 key 写者静默失去互斥。未登记域名 ⇒ 回落全局锁 + WARN(fail-open 到串行,
    并发语义只会更保守, 绝不会变成无锁并发)。白名单单一事实源 = r2_lock_paths.LOCK_DOMAINS。
    """
    raw = os.environ.get(_LOCK_DOMAIN_ENV, "").strip()
    if not raw:
        return None
    if not _LOCK_DOMAIN_RE.match(raw):
        print(
            f"⚠ R2_UPLOAD_LOCK_DOMAIN={raw!r} 非法(只允许小写字母/数字/下划线/连字符, 1-32 位), "
            f"本次回落全局锁(不改并发语义)",
            file=sys.stderr,
        )
        return None
    if raw not in _rlp.LOCK_DOMAINS:
        print(
            f"⚠ R2_UPLOAD_LOCK_DOMAIN={raw!r} 未登记(白名单见 scripts/r2_lock_paths.py "
            f"LOCK_DOMAINS), 本次回落全局锁(不改并发语义; 未登记域自建新锁会静默失去同 key 互斥)",
            file=sys.stderr,
        )
        return None
    return raw


def _domain_upload_lock_path(domain: str) -> Path:
    """域锁路径 = 全局锁路径同目录派生(实现见 r2_lock_paths.domain_lock_path, 单一来源)。"""
    return _rlp.domain_lock_path(domain)


def _release_r2_upload_lock(fd):
    """释放一次域取锁(关闭主 fd 与全局 SH 屏障 fd); 非域锁 fd 直接关闭。"""
    barrier = _BARRIER_FDS.pop(fd, None)
    if barrier is not None:
        _r2_lock_close(barrier, "explicit")
    _r2_lock_close(fd, "explicit")


def _global_upload_lock_path() -> Path:
    """全局上传锁路径(实现见 r2_lock_paths.global_lock_path, 单一来源)。"""
    return _rlp.global_lock_path()


def _small_upload_lock_path() -> Path:
    """小载荷专用锁路径(实现见 r2_lock_paths.small_lock_path, 单一来源)。"""
    return _rlp.small_lock_path()


def _small_channel_max_bytes() -> int:
    """小载荷通道字节上限; env 覆盖, 非法/负数回默认 8MB。"""
    try:
        val = int(os.environ.get(_SMALL_CHANNEL_MAX_BYTES_ENV, str(_SMALL_CHANNEL_MAX_BYTES_DEFAULT)))
    except ValueError:
        return _SMALL_CHANNEL_MAX_BYTES_DEFAULT
    return val if val >= 0 else _SMALL_CHANNEL_MAX_BYTES_DEFAULT


def _route_upload_lock(cmd, files) -> Path:
    """按命令 + 载荷选锁路径(纯函数: 只 stat 本地文件, 零网络/零写入)。

    files: upload-data-files 的文件名列表(相对 STATIC_DIR/data, 也接受绝对路径)。
    见上方常量区的规则说明; 返回 Path, 不创建/不打开任何锁文件。
    """
    global_lock = _global_upload_lock_path()
    if cmd != "upload-data-files":
        return global_lock
    if (os.environ.get(_SMALL_CHANNEL_SWITCH_ENV, "1").strip() == "0"):
        return global_lock
    data_dir = STATIC_DIR / "data"
    total_bytes = 0
    for name in files or ():
        p = Path(name)
        if not p.is_absolute():
            p = data_dir / p
        # 硬闸门: 命中 data-large 取件判据 ⇒ 可能同 key, 一律退回全局锁(不受大小影响)
        if _is_data_large_file(p):
            return global_lock
        try:
            total_bytes += p.stat().st_size
        except OSError:
            continue          # 不存在的文件由 cmd 侧照旧打印「⚠ 无文件」; 不因 stat 失败改变路由
    if total_bytes > _small_channel_max_bytes():
        return global_lock
    return _small_upload_lock_path()

# #239 止血(2026-10-09): 排队等锁心跳间隔(秒,纯可见性)。排队等锁期间每 N 秒往 stderr 打一行,
# 刷新外层看门狗(tmp_log mtime) ⇒ 停滞判据不再把「合法等锁」误判为卡死 kill。取值远小于看门狗
# 停滞阈值(r2_upload_async.sh R2_UPLOAD_STALL_SECS 默认 900s):既足以持续刷新 mtime,又不制造噪音洪流。
# 只加输出: 不动锁语义 / 不动 time.sleep 间隔 / 不动任何超时值。
_R2_LOCK_HEARTBEAT_SECS = 30


def _acquire_r2_upload_lock(timeout=None, skip_if_locked=False, lock_path_override=None):
    """R2 上传统一进程互斥锁(2026-09-23 ④: 直传通道无 deploy.lock → 三路并发抢带宽)。

    deploy 主链的 R2 段在 deploy.lock 内, 但 etf_national_team_backfill.sh:112(upload-etf-hist)、
    turnover_backfill.sh:143/146(upload-intraday/upload-data-large)等直调 upload_r2.py 不持锁,
    可与 deploy 主链 R2 段并发 → 跨境带宽互抢, 单通道变慢被看门狗 kill(9-23 事故诱因之一)。
    本锁收敛到 upload_r2.py 入口: 一切调用方(deploy/backfill/manual)天然互斥。

    默认行为 = 排队(绝不跳过): 拿不到锁就阻塞轮询(任务④硬约束), flock 由内核持有、
    持锁进程退出/被杀自动释放, 不会死持。timeout 只是极端兜底护栏: 超时 → stderr 提示
    + exit 1(fail-closed, 显式失败走调用方既有告警链, 不静默跳过、不造静默缺口)。
    正常等待时间 = 前一个上传通道实际耗时(有界, 见 deploy.sh run_r2_upload ③估算看门狗)。

    #239 止血(2026-10-09): 排队等锁期间每 _R2_LOCK_HEARTBEAT_SECS 秒往 stderr 打一行
    「⏳ 等待 R2 上传锁 Ns(上限 timeout)」——**纯可见性**, 让外层看门狗能把「合法等锁」
    与「真卡死」分开(此前排队分支除 sleep(2) 外零输出, 撞上长持锁者时被停滞判据误杀)。
    锁语义 / sleep 间隔 / 超时值 / 看门狗判据一律未动。

    timeout 缺省读 env R2_UPLOAD_LOCK_TIMEOUT(默认 7300), 只约束「排队等锁」时长上限。
    与 deploy.sh run_r2_upload 看门狗的关系: 看门狗上限按通道显式/按字节量估算, 无单一统一值
    (大部分通道 900s, trade-sim-json 1800, verify-r2 7200, 估算通道上限 7200; fund-nav 已拆出
    deploy 主链改 fund_nav_upload_async.sh 异步上传(2026-09-23 P1 主链有界化), 不再受 deploy.sh
    看门狗约束——异步独立进程 + checkpoint 断点续传, 由 async 脚本 notify 告警兜底)。
    等锁方实际等待 = 持锁进程实际持有时间(持锁方 R2 段完成才释放锁; deploy 持锁时长受其
    看门狗 kill 约束, 实测远小于对应上限)。默认 7300 对任何通道都给足余量, 保证等锁方总能
    等得到锁、不因等锁超时误伤 deploy 正常长通道; 真死锁(持锁方 hang)则由本
    timeout 兜底 fail-closed(exit 1, 走调用方既有告警链), 不会 fail-open 无锁上传破互斥保证,
    也不会静默留缺口。

    skip_if_locked(opt-in, 2026-09-24 硬化 P1-A; #217① 2026-10-06 加有界等锁重试):
    高频/下轮可重试通道专用。拿不到锁时**先在有界窗口内轮询重试**(env
    R2_UPLOAD_SKIP_RETRY_SECS, 默认 60s, 2s 间隔)——窗口内拿到锁则正常上传(不打印
    SKIPPED_LOCKED, 不参与连续轮次计数, 消除网络抖动/瞬时撞锁噪声); 窗口内仍拿不到才返回
    _SKIP_R2_LOCKED 哨兵(不排队), 由 __main__ 统一打印可 grep 的 SKIPPED_LOCKED 行 + exit 0
    (不触发调用方 `|| 告警邮件` 分支)。跳过 = 本轮不传, 下一轮 10min 后自然重试, 对
    intraday_snapshot/overfit_monitor/fetch_news 这类高频或兜底链通道是安全的;
    对 deploy.sh 日链 data-large/kelly-parts 等「跳过就留数据缺口」的低频通道**不适用**(它们
    不带该 flag, 保持排队语义不变)。**真缺口判别保持**: schedule_monitor 对「连续 3 轮仍
    SKIPPED_LOCKED」照常 SEVERE(重试只把瞬时撞锁从计数里剔除, 不放松阈值)。
    R2_UPLOAD_SKIP_RETRY_SECS=0 恢复旧行为(拿不到锁立即跳过)。

    list/delete/download-db/clean-data-backup 等只读/低频调试命令不走本锁(避免排查时被上传阻塞);
    upload(单文件 <100KB)轻量命令豁免。upload-db/upload-claude-backup/upload-decommissioned
    等私有桶备份也持锁(与主数据上传互斥, 防抢带宽)。

    lock_path_override(A 方案, 2026-10-23): 指定本次要拿哪把锁文件; None(默认)= 沿用
    env R2_UPLOAD_LOCK / 生产全局锁路径 ⇒ **现有调用方行为逐字不变**。设计意图是让同一条
    flock/心跳/超时/fail-closed 逻辑服务两个锁文件(零行为分叉), 供 upload-data-files 的小载荷
    走独立小锁(见 _route_upload_lock)。两把锁的键集不相交前提见方案 §2.6 与
    cmd_upload_all_data 的台账排除(B0-1)。
    """
    if timeout is None:
        try:
            timeout = int(os.environ.get("R2_UPLOAD_LOCK_TIMEOUT", "7300"))
        except ValueError:
            timeout = 7300
    # 锁方案(按产物域分锁, 2026-10-28):
    #   lock_path_override(小载荷通道) ⇒ 单锁, 行为逐字不变;
    #   未声明域                    ⇒ 全局锁 EX, 行为逐字不变;
    #   声明域                      ⇒ 域锁 EX + 全局锁 SH 屏障。
    # fcntl 常量在运行期取(便于单测断言 modes), 一律 LOCK_NB 轮询 + 统一 deadline。
    lock_path_override = (Path(lock_path_override) if lock_path_override is not None else None)
    domain = None
    if lock_path_override is not None:
        lock_path = lock_path_override
        lock_plan = [(lock_path_override, fcntl.LOCK_EX)]
    else:
        domain = _lock_domain()
        if domain is None:
            lock_path = _global_upload_lock_path()
            lock_plan = [(lock_path, fcntl.LOCK_EX)]
        else:
            lock_path = _domain_upload_lock_path(domain)
            lock_plan = [(lock_path, fcntl.LOCK_EX),
                         (_global_upload_lock_path(), fcntl.LOCK_SH)]
            print(f"🔒 R2 上传锁域: {domain}(域锁 {lock_path}, 并持全局屏障 SH)",
                  file=sys.stderr, flush=True)
    # fds 与 lock_plan 一一对应: open 循环成功走完后两者等长, 下标访问安全(不再两列表平行漂移)。
    fds = []
    for _i, (_p, _mode) in enumerate(lock_plan):
        try:
            fds.append(os.open(str(_p), os.O_CREAT | os.O_RDWR, 0o644))
            # 命令名白名单；不打印任意 argv（可能含路径、密钥或用户输入）。
            command = sys.argv[1] if len(sys.argv) > 1 else ""
            safe_commands = {"upload", "upload-lab", "upload-trade-sim", "upload-trade-sim-json",
                             "upload-index", "upload-etf-hist", "upload-fund-nav", "upload-accum-nav",
                             "upload-industry", "upload-public-fund", "upload-offshore-fund",
                             "upload-fund-score", "upload-etf-score", "upload-data-large",
                             "upload-all-data", "upload-data-files", "upload-intraday", "upload-turnover",
                             "upload-kelly-parts", "upload-kelly-parts-sdc", "upload-kelly-snapshots",
                             "upload-db", "upload-large-json", "upload-claude-backup",
                             "upload-decommissioned", "upload-state-capture", "verify-r2", "verify-channels", "purge-low-freq"}
            _R2_LOCK_OBSERVATIONS[fds[-1]] = {
                "path": str(_p), "stage": "override" if lock_path_override is not None
                else ("domain" if domain is not None and _i == 0 else "global"),
                "mode": "EX" if _mode == fcntl.LOCK_EX else "SH",
                "domain": domain, "pid": os.getpid(),
                "command": command if command in safe_commands else "other",
            }
            try:
                stat = os.fstat(fds[-1])
                _R2_LOCK_OBSERVATIONS[fds[-1]]["identity"] = (stat.st_dev, stat.st_ino)
            except OSError:
                pass  # 观测失败不改变原有取锁行为
        except OSError as e:
            # 失败路径统一先释放已打开的 fd(防泄漏), 再按位置分流:
            for _fd in fds:
                _r2_lock_close(_fd, "open_failed")
            if _i == 0:
                # 第一把(域锁/全局 EX)打不开: 保留既有 fail-open 行为(不持锁继续, 调用方自知)
                print(f"⚠ 无法打开 R2 上传锁 {_p}({e}), 不持锁继续(并发风险自知)",
                      file=sys.stderr)
                return None
            # 屏障锁打不开: fail-closed, 保留原始 OSError 让调用方明确感知
            # (不退化为仅持域锁——既防 fds/lock_plan 下标漂移致 IndexError, 也防破互斥保证)
            print(f"✗ 无法打开 R2 全局屏障锁 {_p}({e}), 拒绝本次上传(fail-closed, 已释放域锁)",
                  file=sys.stderr, flush=True)
            raise
    fd = fds[0]
    if len(fds) > 1:
        _BARRIER_FDS[fd] = fds[1]

    def _release_all(reason):
        _BARRIER_FDS.pop(fd, None)
        for _fd in fds:
            _r2_lock_close(_fd, reason)

    deadline = time.time() + timeout
    # #217①: skip_if_locked 的有界等锁重试窗口(秒)。撞锁后先轮询重试(2s 间隔), 窗口内
    # 拿到锁 -> 正常上传(静默, 不打印 SKIPPED_LOCKED、不参与连续轮次计数); 窗口内仍拿不到
    # -> 才 SKIPPED_LOCKED(真缺口判别保持)。0=旧行为(拿不到锁立即跳过), 向后兼容。
    if skip_if_locked:
        try:
            skip_retry_secs = int(os.environ.get("R2_UPLOAD_SKIP_RETRY_SECS", "60"))
        except ValueError:
            skip_retry_secs = 60
        if skip_retry_secs < 0:
            skip_retry_secs = 0
    else:
        skip_retry_secs = 0
    skip_deadline = None
    # #239 止血: 排队等锁心跳基准(纯可见性, 不影响锁/sleep/超时语义)。
    wait_started_at = time.time()
    last_beat_at = wait_started_at
    while True:
        pending_path = None
        for _i, (_p, _mode) in enumerate(lock_plan):
            state = _R2_LOCK_OBSERVATIONS[fds[_i]]
            if "wait_started_mono" not in state:
                state["wait_started_mono"] = time.monotonic()
                _r2_lock_event(fds[_i], "wait")
            try:
                fcntl.flock(fds[_i], _mode | fcntl.LOCK_NB)
                if "acquired_mono" not in state:
                    state["acquired_mono"] = time.monotonic()
                    _r2_lock_event(fds[_i], "acquired")
            except OSError:
                pending_path = _p
                break
        if pending_path is None:
            for _fd in fds:
                # 全部屏障拿齐才是工作段；domain 提前持有时间不会冒充实际上传工作。
                _R2_LOCK_OBSERVATIONS[_fd]["work_started_mono"] = time.monotonic()
                _r2_lock_event(_fd, "work_started")
            return fd
        if pending_path:  # 恒真(走到这里必然有锁没拿到); 保持原分支缩进层级
            if skip_if_locked:
                if skip_deadline is None:
                    skip_deadline = time.time() + skip_retry_secs
                if skip_retry_secs > 0 and time.time() < skip_deadline:
                    time.sleep(2)
                    continue
                _release_all("skip_locked")
                print(
                    "SKIPPED_LOCKED: R2 上传锁被占用, 跳过本轮上传"
                    f"(--skip-if-locked, 已等锁重试 {skip_retry_secs}s 仍未拿到, 下轮重试)",
                    file=sys.stderr,
                )
                return _SKIP_R2_LOCKED
            now = time.time()
            if now >= deadline:
                print(
                    f"✗ R2 上传锁 {pending_path} 排队等待超 {timeout}s 仍被占用, 拒绝本次上传"
                    f"(fail-closed, 防与持锁进程并发抢带宽; 持锁进程退出自动释放锁, 若长期占用"
                    f"请人工 `lsof {pending_path}` 排查持锁进程, 等其结束或等 timeout 后重试)",
                    file=sys.stderr,
                )
                # C 方案(2026-10-23): 只读探测「谁占着锁」并落一行, 排障不用再反推。
                # 探测本身失败(无 lsof/超时/权限)只返回空串, 绝不影响 fail-closed 语义。
                _holder = probe_lock_holder(pending_path)
                if _holder:
                    # 旧探针文本可能含完整 argv；入口只保留数字 PID，不能把凭据带入日志。
                    _pids = re.findall(r"\bpid=(\d+)\b", _holder)
                    _safe_holder = "; ".join(f"pid={p}" for p in _pids) or "PID未知"
                    print(f"   占锁进程候选(lsof 只读): {_safe_holder}", file=sys.stderr, flush=True)
                _release_all("wait_timeout")
                sys.exit(1)
            # #239 止血(仅加可见性): 排队等锁期间每 _R2_LOCK_HEARTBEAT_SECS 秒打一行到 stderr,
            # **刷新 tmp_log mtime** ⇒ 外层看门狗停滞判据(默认 900s)不再把「合法等锁」误判成
            # 「卡死」而 kill 健康进程。flush=True 保证落盘即时(不依赖解释器行缓冲)。
            # 只加输出: sleep 间隔(2s)/超时(deadline)/锁语义一律未改。
            if now - last_beat_at >= _R2_LOCK_HEARTBEAT_SECS:
                print(
                    f"⏳ 等待 R2 上传锁 {int(now - wait_started_at)}s(上限 {timeout}s, "
                    f"持锁进程可用 lsof {pending_path} 排查)",
                    file=sys.stderr, flush=True,
                )
                last_beat_at = now
            time.sleep(2)


def _acquire_lock_for_command(cmd, filenames, skip_if_locked=False):
    """__main__ 取锁段单点(A 方案 A3, 2026-10-23): 先路由目标锁, 再统一拿锁。

    - upload-data-files 命中**小载荷通道** ⇒ 传 lock_path_override=小锁(单锁, 行为同 2026-10-23 方案);
    - upload-data-files 落**全局路径**(大载荷/回滚开关) 或其余命令 ⇒ 不传 override,
      由 _acquire_r2_upload_lock 按 env R2_UPLOAD_LOCK_DOMAIN 决定「域锁 EX + 全局 SH」或全局 EX;
      未声明域 = 逐字保持改动前行为。
    返回值与 _acquire_r2_upload_lock 一致(fd / _SKIP_R2_LOCKED / None), fail-closed 语义沿用。
    抽成函数只为让「__main__ 到底拿了哪把锁」可被单测直接断言(原内联在 __main__ 里不可测,
    若改用子进程验证会被本机 export-guard L2 拦在取锁之前, 见 docs/ops/r2-lock-plan-20261023.md §2.4 用例2)。
    """
    if (cmd == "upload" and len(filenames) >= 2 and filenames[1].startswith("data/")
            and filenames[1][5:] in build_export_manifest()):
        try:
            key_timeout = min(10, max(0, int(os.environ.get("R2_UPLOAD_LOCK_TIMEOUT") or "10")))
        except ValueError:
            key_timeout = 10
        return _acquire_r2_upload_lock(
            timeout=key_timeout,
            lock_path_override=_rlp.key_lock_path(f"{BUCKET}/{filenames[1]}"))
    if cmd == "upload-data-files":
        target = _route_upload_lock(cmd, filenames)
        if target == _global_upload_lock_path():
            return _acquire_r2_upload_lock(skip_if_locked=skip_if_locked)
        return _acquire_r2_upload_lock(
            skip_if_locked=skip_if_locked,
            lock_path_override=target)
    return _acquire_r2_upload_lock(skip_if_locked=skip_if_locked)


def _retry_round_summary_atexit(cmd):
    """#462 修③(2026-12-29, RCA §3.3): retry 级事件轮级汇总(进程收尾 atexit 调)。

    r2_safe_write 的重试事件(readback_empty/connection 族)重试后成功 = 旧链全静默
    (12-28 实测 58 条 readback_empty + 27 次 connection 零汇总零告警, 通道带病运转
    无人知晓)。收尾把本轮计数汇总打一行 stderr + 发一条 notice(dedup 6h)。
    L48 安全: env R2_RETRY_SUMMARY_DISABLE=1 ⇒ 只打日志不发通知(scripts/tests/conftest.py
    setdefault 兜住全部测试会话, 子进程 env 继承; 生产不设照常发)。异常绝不抛出
    (atexit 内抛错会掩盖主流程退出码)。"""
    try:
        import r2_safe_write
        _line = r2_safe_write.format_retry_summary(cmd or "upload_r2")
        if not _line:
            return
        print(_line, file=sys.stderr, flush=True)
        if os.environ.get("R2_RETRY_SUMMARY_DISABLE") == "1":
            return
        sys.path.insert(0, str(ROOT / "scripts"))
        import notify  # noqa: E402
        _dedup_key = "r2_write_retry_summary_" + (cmd or "upload_r2")
        if not notify.check_dedup(_dedup_key, 21600):
            _notify_result = notify.send(
                "[通知] R2 写入重试轮级汇总",
                _line + "\n均为重试级事件(重试后恢复), 逐条详情见日志 R2_WRITE_RETRY 行; "
                "偶发抖动无需处置, 高频复发说明跨境通道持续劣化, 请关注。",
                from_prefix="[通知]",
                ledger_key=_dedup_key,
            )
            if _verify_r2_notification_handled(_notify_result):
                notify.update_dedup(_dedup_key)
    except Exception as _e:   # noqa: BLE001
        try:
            print(f"⚠ R2 写入重试轮级汇总失败(不阻塞): {_e}", file=sys.stderr)
        except Exception:
            pass


if __name__ == "__main__":
    # --dry-run 全局标志(验收自测): 引擎只打印「将传 N/M」不 PUT(不写状态, 不 purgate)。
    _dry_requested = "--dry-run" in sys.argv
    if _dry_requested:
        _DRY_RUN = True
        sys.argv = [a for a in sys.argv if a != "--dry-run"]
    # --skip-if-locked 全局标志(2026-09-24 硬化 P1-A): 高频/下轮可重试通道 opt-in——
    # 拿不到锁立即打印 SKIPPED_LOCKED 标记行 + exit 0(不排队, 不触发调用方 || 告警分支)。
    # 默认不带该 flag = 排队语义不变(deploy.sh 日链低频/漏传留缺口通道不受影响)。
    if "--skip-if-locked" in sys.argv:
        _SKIP_IF_LOCKED = True
        sys.argv = [a for a in sys.argv if a != "--skip-if-locked"]
    else:
        _SKIP_IF_LOCKED = False
    # --skip-if-same(2026-12-28, 调研 docs/ops/alert-triage-20261228.md 条2): 仅 upload-data-files
    # 消费——PUT 前 HEAD 比 ETag, 与 R2 逐位一致(md5)的文件跳过 PUT+purge(幂等, 防盲推);
    # 输出 SKIPPED_SAME 标记供 push_schedule_stats.sh 判读。其他命令传入=误用, 硬报错
    # (同 #116 --dry-run 被静默忽略的病灶, 不静默失效)。
    _skip_if_same_requested = "--skip-if-same" in sys.argv
    if _skip_if_same_requested:
        sys.argv = [a for a in sys.argv if a != "--skip-if-same"]
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    # #116(2026-09-27): --dry-run 对不消费它的命令静默失效(仍真写生产桶) → 硬报错。
    # 传 --dry-run 但命令不在消费白名单 = 用户/测试 agent 误用(flag 会被静默移除后命令照常写生产 R2)。
    # 唯一隔离手段 = R2_BACKUP_BUCKET=<不存在的桶名>(实测 404 零污染)。
    if _dry_requested and cmd not in _DRY_RUN_CONSUMERS:
        sys.exit(
            f"✗ 该命令不支持 --dry-run({cmd or '(无命令)'} 不消费该 flag): --dry-run 会被静默忽略, "
            f"命令仍会真写生产 R2 桶 {BACKUP_BUCKET}。\n"
            f"  请改用 R2_BACKUP_BUCKET=<不存在的桶名>(如 demo-nowhere)做隔离, 否则会真写生产桶。"
        )
    if _skip_if_same_requested and cmd != "upload-data-files":
        sys.exit(
            f"✗ --skip-if-same 仅 upload-data-files 支持({cmd or '(无命令)'} 不消费该 flag): "
            f"静默忽略会导致调用方误以为已按「一致跳过」语义执行, 已拒绝执行。"
        )
    guard_repo_default(cmd)                     # #75 分级闸:REPO 缺省且非白名单命令 → exit 3
    # ④ R2 上传统一互斥锁: 只读/单文件小命令豁免, 其余 upload_*/verify_*/purge_* 持锁排队。
    #    A 方案(2026-10-23): upload-data-files 小载荷改走独立小锁(其余命令不变), 见 _acquire_lock_for_command。
    if cmd and cmd not in {"list", "delete", "download-db", "clean-data-backup", "upload", "channel-fail-report"}:
        _lock = _acquire_lock_for_command(cmd, sys.argv[2:], skip_if_locked=_SKIP_IF_LOCKED)
        if _lock is _SKIP_R2_LOCKED:
            sys.exit(0)   # SKIPPED_LOCKED 已在 _acquire 内打印到 stderr; 退出码 0 不触发告警邮件
        # #364: 内层工作预算**锁拿到之后**才起表(等锁由 R2_UPLOAD_LOCK_TIMEOUT 管, 不占工作预算)。
        # env 未设 ⇒ 空操作, 行为逐字不变。
        _work_budget_begin(cmd)
        # #462 修③: 进程收尾发 retry 级事件轮级汇总(见 _retry_round_summary_atexit docstring)。
        atexit.register(_retry_round_summary_atexit, cmd)
    if cmd == "recover-protected":
        cmd_recover_protected()
    elif cmd == "list":
        # list [prefix] [bucket]   bucket 默认 signal-data;查私有桶(如 signal-backup)时显式传
        prefix = sys.argv[2] if len(sys.argv) > 2 else ""
        bucket = sys.argv[3] if len(sys.argv) > 3 else None
        cmd_list(prefix, bucket)
    elif cmd == "upload":
        cmd_upload(sys.argv[2], sys.argv[3])
    elif cmd == "upload-lab":
        cmd_upload_lab()
    elif cmd == "upload-trade-sim":
        cmd_upload_trade_sim()
    elif cmd == "upload-trade-sim-json":
        cmd_upload_trade_sim_json()
    elif cmd == "upload-index":
        cmd_upload_index()
    elif cmd == "upload-etf-hist":
        # upload-etf-hist  ETF 全史日K etf/{code}-all.json -> R2 etf/ 前缀(#10, 2026-08-22)
        cmd_upload_etf_hist()
    elif cmd == "upload-fund-nav":
        # upload-fund-nav  基金全史净值 nav_bucket/{xx}.json(256桶) -> R2 nav_bucket/ 前缀(#11, 2026-08-25)
        cmd_upload_fund_nav()
    elif cmd == "upload-accum-nav":
        # upload-accum-nav  ETF 全史累计净值 per-ETF 拆分 accum_nav/{code}.json -> R2 accum_nav/ 前缀(2026-09-17 懒加载)
        cmd_upload_accum_nav()
    elif cmd == "upload-industry":
        cmd_upload_industry()
    elif cmd == "upload-public-fund":
        cmd_upload_public_fund()
    elif cmd == "upload-offshore-fund":
        cmd_upload_offshore_fund()
    elif cmd == "upload-fund-score":
        cmd_upload_fund_score()
    elif cmd == "upload-etf-score":
        cmd_upload_etf_score()
    elif cmd == "upload-data-large":
        cmd_upload_data_large()
    elif cmd == "upload-kelly-parts":
        # signal_kelly_trades_parts/ 分片(recent+tYYYY, 首页模拟回测弹窗分片加载)
        cmd_upload_kelly_parts()
    elif cmd == "upload-kelly-parts-sdc":
        # #91(2026-09-06) 当日收盘对比档分片(signal_kelly_trades_sdc_parts/, 凯利页「买入口径」切换用)
        cmd_upload_kelly_parts_sdc()
    elif cmd == "upload-kelly-snapshots":
        # signal_kelly_snapshots/ 每日快照+演进 index(lab 凯利区「演进」入口)
        cmd_upload_kelly_snapshots()
    elif cmd == "upload-all-data":
        cmd_upload_all_data(publication_lock_held=
                            _lock is not None and _lock_domain() in (None, "data"))
    elif cmd == "upload-turnover":
        cmd_upload_turnover(sys.argv[2] if len(sys.argv) == 3 else "")
    elif cmd == "upload-intraday":
        cmd_upload_intraday()
    elif cmd == "upload-data-files":
        # upload-data-files [--skip-if-same] <file1> [file2] ...  上传指定文件到 R2 data/ 前缀 + purge
        # 阶段3：替代 push_schedule_stats/gold_night/update_lab 的 git push 数据
        # --skip-if-same(2026-12-28): 传给 cmd_upload_data_files(PUT 前比 ETag, 一致跳过;
        # 见该函数 docstring 与 docs/ops/alert-triage-20261228.md 条2)
        files = sys.argv[2:]
        if not files:
            sys.exit("用法: upload-data-files [--skip-if-same] <file1> [file2] ...")
        cmd_upload_data_files(files, skip_if_same=_skip_if_same_requested)
    elif cmd == "purge-low-freq":
        # purge-low-freq  deploy 末尾统一 purge 低频文件(决策清单项5, 2026-08-18)
        sys.exit(0 if cmd_purge_low_freq() else 1)
    elif cmd == "verify-r2":
        # verify-r2  周期全量对账(层3 防漏传机检): 周日全量对账+平日增量对账, deploy.sh 每日调用
        cmd_verify_r2()
    elif cmd == "verify-channels":
        # verify-channels <desc...>  deploy.sh 收尾降噪轻量对账(改动1, 2026-09-21 R2 根治):
        # 对 R2_FAIL 失败通道抽查关键文件 R2 HEAD, 数据完整 exit 0(改普通日志不告警),
        # 真缺文件 exit 1(照常告警)。
        cmd_verify_channels(sys.argv[2:])
    elif cmd == "channel-fail-report":
        # channel-fail-report <record> [--format text|html] [--expect <desc...>]
        # 2026-12-04: 包装层降噪用 —— 把 R2_CHANNEL_FAIL_RECORD(JSONL) 聚合成聚合告警/notice 正文。
        sys.exit(cmd_channel_fail_report(sys.argv[2:]))
    elif cmd == "upload-db":
        cmd_upload_db()
    elif cmd == "upload-state-capture":
        # upload-state-capture <set_dir>  状态集合成套归档 -> signal-backup2/backup/state_*.tar.gz
        # (backup_db.sh STATE_CAPTURE_ENABLED=1 链; proof 契约同 upload-db, 见 cmd_upload_state_capture)
        cmd_upload_state_capture(sys.argv[2] if len(sys.argv) > 2 else "")
    elif cmd == "standby-manifest":
        # standby-manifest <set_dir> <db_proof.json> <state_proof.json>
        # G3/G4(2026-11-15): 把同轮已上传的捕获集合/DB 最新版本映射成备用机同步清单
        # standby/manifest_latest.json(备用机 standby_sync.py 唯一入口)。默认关:
        # 未设 STANDBY_MANIFEST_ENABLED=1 时打印跳过并 exit 0(零 R2 接触), 见 standby_manifest.py。
        import standby_manifest
        sys.exit(standby_manifest.main(sys.argv[2:], s3_request=s3_request,
                                       s3_head=s3_head, bucket=BACKUP_BUCKET))
    elif cmd == "upload-large-json":
        # upload-large-json [--dry-run] [--full]  staticdata 备份 git 排除的大 JSON -> 私有桶 large-json/
        # (2026-09-25, 排除对象清单来源 large_json_excludes.py --print)
        # key 格式(#126, 2026-09-30): 默认固定前缀 large-json/<相对路径>.gz(唯一副本增量复用);
        #   R2_LARGE_JSON_DATE_PREFIX=1 逃生门回旧 large-json/<日期>/<路径>.gz。
        # --dry-run(2026-09-26 F1): 走全局 _DRY_RUN 标志, 只打印清单计划动作, 零 R2 接触。
        # --full(#149e, 2026-10-01): 手动强制全量 HEAD 校验(防状态与 R2 长期 drift),
        #   等价 R2_LARGE_JSON_FORCE_FULL=1; 首跑/状态损坏/周日仍自动全量。
        cmd_upload_large_json()
    elif cmd == "upload-claude-backup":
        # upload-claude-backup [local_path]  Claude 自我备份 tar.gz -> signal-backup2/claude-backup/
        local_path = sys.argv[2] if len(sys.argv) > 2 else None
        cmd_upload_claude_backup(local_path)
    elif cmd == "upload-decommissioned":
        # upload-decommissioned <local_path> <key_name>  退役归档 -> signal-backup2/decommissioned/
        local = sys.argv[2]
        key_name = sys.argv[3]
        cmd_upload_decommissioned(local, key_name)
    elif cmd == "download-db":
        # download-db <name> [out_dir]  从 signal-backup2 下载最新 backup/<name>_YYYYMMDD.db[.gz]
        # 返回解压后 .db 路径(stdout)。用于 verify_backup.sh 恢复演练。
        name = sys.argv[2]
        out_dir = sys.argv[3] if len(sys.argv) > 3 else None
        cmd_download_latest_db(name, out_dir)
    elif cmd == "delete":
        # delete <key> [bucket]  bucket 默认 signal-data
        key = sys.argv[2]
        bucket = sys.argv[3] if len(sys.argv) > 3 else None
        cmd_delete(key, bucket)
    elif cmd == "clean-data-backup":
        cmd_clean_data_backup()
    elif cmd == "prune-protected-versions":
        # prune-protected-versions [--yes] [--expect N] [--window-days N] [--scope nav|data|all]
        # 清理备份桶 protected-versions 旧版快照(nav 默认; --scope data/all 为 overfit 两键; 2026-12-07)
        cmd_prune_protected_versions()
    else:
        sys.exit(
            "用法: upload_r2.py [list [prefix]|upload-lab|upload-trade-sim|"
            "upload-trade-sim-json|upload-index|upload-industry|upload-public-fund|"
            "upload-offshore-fund|upload-fund-score|upload-etf-score|upload-etf-hist|"
            "upload-fund-nav|upload-accum-nav|upload-data-large|upload-kelly-parts|upload-kelly-parts-sdc|upload-db|upload-large-json|"
            "upload <local> <key>|delete <key> [bucket]|clean-data-backup|"
            "upload-claude-backup [path]|upload-decommissioned <local> <key_name>|"
            "upload-state-capture <set_dir>|standby-manifest <set_dir> <db_proof> <state_proof>|"
            "upload-turnover <small|large>|upload-all-data|upload-intraday|purge-low-freq|verify-r2|"
            "verify-channels <desc...>|channel-fail-report <record> [--format text|html] [--expect <desc...>]|"
            "prune-protected-versions [--yes] [--expect N] [--window-days N] [--scope nav|data|all]]"
        )
