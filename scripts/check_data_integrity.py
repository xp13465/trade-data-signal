#!/usr/bin/env python3
"""check_data_integrity.py - 数据产物校验脚本

校验 static-site/data/ + data/ 下的关键 JSON 产物 + 主库关键指标行，拦截线上事故：
1. board_etf_map 空数组占比过高（"全部无 ETF"事故，etf_index_map.json 丢失致 broad 指数全空）
2. boot.json 嵌的 overview.date 与 overview.json.date 不一致（"成交额显示昨日值"事故）
3. intraday_snapshot amount_forecast 异常爆炸（"9.52 万亿/15 万亿"事故）
4. 关键文件不存在（etf_index_map.json 丢了 / boot.json 丢了 等）
5. a_fund_north_quarterly 最新季度行存在（CCASS 季度闸门/采集异常致指标缺失/滞后时静默）
6. export 导出面全量在位（P1-D2，单一事实源=export.py EXPORT_MANIFEST，防新数据类别
   「生成了没上线」静默缺失盲区，见 docs/bug-pattern-site-audit-20260823.md D 族）

用法:
  python scripts/check_data_integrity.py                     # 全量校验
  python scripts/check_data_integrity.py --file PATH         # 单文件校验
  python scripts/check_data_integrity.py --strict            # warn 当 fail
  python scripts/check_data_integrity.py --deploy-mode       # deploy 接入(阻断级 fail 才阻断)
  python scripts/check_data_integrity.py --data-dir DIR      # 指定 static-site/data/ 路径
  python scripts/check_data_integrity.py --summary-file P    # 分级明细 JSON(deploy 告警正文用)

退出码(2026-10-21 起分级):
  0 = 全通过(含 warn)
  1 = 有**阻断级** fail(任何模式); 非 deploy 模式下任一 fail 也是 1(手动排查要看见)
  2 = 有 warn 且 --strict（手动排查用；--deploy-mode 不因 warn 阻断）
  3 = --deploy-mode 下**只有告警级** fail(不阻断部署, deploy.sh 发告警并继续)

分级规则见 ALERT_ONLY_CHECKS: 上游独立产物(缺/滞后只降级展示、deploy 修不了)= 告警级;
其余(本部署链生成/校验, 错=用户看到错数据或断链)= 阻断级(默认)。
例外(刻意保持阻断级, 不在 ALERT_ONLY_CHECKS): fund_nav(用户 2026-10-13 拍板 + DB↔产物
正确性维度 + deploy 有重建能力)与 changelog_current_version(强制改码补条目), 见清单处注释。

deploy.sh 接入:
  "$PY" "$REPO/scripts/check_data_integrity.py" --deploy-mode --data-dir "$REPO/static-site/data" \
      --summary-file "$REPO/data/check_data_integrity_summary.json"
  rc=0 继续 / rc=3 告警后继续 / 其他 exit
"""
from __future__ import annotations

import argparse
import collections
import json
import math
import os
import re
import sqlite3
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

from pick_repo import data_root  # noqa: E402  (#384 批4: 数据根唯一权威入口)

try:  # 线上 R2 fetch 的 CA 证书: 优先 certifi; 裸系统 python 无 certifi 时回退 unverified
    import certifi as _certifi
except ImportError:  # pragma: no cover
    _certifi = None

# ── 阈值常量 ──────────────────────────────────────────────────────────────────
BOARD_ETF_EMPTY_FAIL_RATIO = 0.80   # 空数组占比 >=80% = FAIL（近全空，事故级）
# codex-001 medium: deploy 模式标志(模块级, main() 按 --deploy-mode 赋值),
# 供个别校验项在 deploy 链收紧阈值(fund_nav 覆盖率 <98% FAIL)
_deploy_mode = False
BOARD_ETF_EMPTY_WARN_RATIO = 0.30   # >=30% = WARN（broad 指数全空，etf_index_map 缺失级）
AMOUNT_FORECAST_FAIL = 50000        # amount_forecast > 50000 亿 = FAIL（9.52 万亿/15 万亿事故）
STALE_DAYS_WARN = 3                 # date 滞后 >3 天 = WARN（日频数据可能停更）
STALE_DAYS_FAIL = 7                 # date 滞后 >7 天 = FAIL

# fund_score.json 基金数量下限（#437a 数据巡逻 P1-2，2026-12-25 加）
# 依据（云上实测，2026-12-25）：export_fund_score.py 默认 --top-n 2000，正常每天恒定导出
# 2000 只 —— staticdata 仓近 12 次提交（2026-12-01..12-24）逐份解析 count 全部 = 2000；
# public_fund.db 近 30 个 score_date 每交易日 2000 / 周内全量重算日 28890 行。
# 取 max(1000, 0.9 × 近 30 日中位 2000) = 1800：留 10% 余量吸收合法波动，同时能拦住
# 「部分行没算出来 / 导出被截断」这类塌陷（此前只判 count>0，200 也能过）。
# ⚠️ 登记点：若 export_fund_score.py 的 top_n 默认值下调，必须同步本常量（与生成器口径绑定）。
FUND_SCORE_MIN_COUNT = 1800

# track_score 跨产物一致性（#29, 2026-08-22 全量两两对比替代旧 5 样本三版本抽样）
# overview.json 与 index/{id}-all.json 都是 board_etf_map.json 的快照（同源透传），
# 快照语义 = 全等（浮点安全容差 _TS_EQ_TOL）；不等 = 不同 build 产物混用：
#   map vs index 不等 = 增量门控漏依赖回归（#29 本体：733/1412 对滞后 1-2 天）
#   overview vs map 不等 = 必更白名单(MUST_RECOMPUTE)失效回归信号
_TS_EQ_TOL = 1e-6
# etf_since_return 非 null 占比阈值（走势卡 ETF 至今盈亏注入失败拦截）
ETF_SINCE_RETURN_FAIL_RATIO = 0.90  # <90% = FAIL（后端注入失败）
ETF_SINCE_RETURN_WARN_RATIO = 0.95  # <95% = WARN

# 关键文件清单（存在性校验）
# static-site/data/ 下的部署产物 + data/ 下的构建依赖
KEY_FILES_STATIC = [
    "overview.json",
    "signals_today.json",  # C3(2026-10-17) 拆产物: 首页信号卡独立来源, 与 overview.json 同批生成/同 ttl=0, 缺=信号卡空(§fix555 同类)
    "boot.json",
    "intraday_snapshot.json",
    "schedule_stats.json",
    "fund_score.json",
    "ad_line.json",
    "a-stock-1y.json",
    "summary.json",
]
KEY_FILES_REPO_DATA = [
    "board_etf_map.json",
    "etf_index_map.json",
]

# broad 市场指数（board_etf_map 中应有 ETF 的关键指数）
BROAD_INDICES = ["sh", "sz", "sz50", "hs300", "csi500", "csi1000", "kc50", "cyb"]


# ── 工具函数 ──────────────────────────────────────────────────────────────────
def _load_json(path: Path) -> tuple[object, str | None]:
    """安全加载 JSON，返回 (data, error_msg)。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f), None
    except FileNotFoundError:
        return None, f"文件不存在: {path}"
    except json.JSONDecodeError as e:
        return None, f"JSON 解析失败: {path}: {e}"
    except Exception as e:
        return None, f"读取失败: {path}: {type(e).__name__}: {e}"


def _load_local_first(data_dir: Path, rel_name: str) -> tuple[object, str | None, str]:
    """先读**本机待上传副本**(data_dir/rel_name), 缺失才回退 R2; 返回 (data, err, src)。

    2026-10-21 治自锁(10-21 实测): nextday_plan_generator 22:30 生成 → 写本地
    `data/` + `static-site/data/` → 再**自己** upload 到 R2。deploy(17:50) 若只读 R2,
    一旦该生成器的 R2 上传超时/滞后, 校验就 FAIL → deploy 退出 → 但 deploy 本身既不生成
    也不上传该文件 ⇒ R2 永远不会因这次 deploy 变新 = 真自锁(10-20 22:30 upload 480s 超时
    后, 10-21 全天 19 次部署全被 `nextday_plan date=20261019` 掐死)。
    本地副本就是 deploy 即将上传的版本, 且生成器先写本地再传 R2 ⇒ 本地更新鲜, 用它校验
    既能放行正常部署, 又不放松**内容合法性**(解析失败/结构错误照样 FAIL)。
    """
    local = data_dir / rel_name
    if local.exists():
        data, err = _load_json(local)
        if err:
            # 本地副本存在但坏 = 将上传版本损坏 ⇒ 直接 FAIL, 不降级查 R2(同 s06 口径)
            return None, f"本地副本损坏: {err}", "local"
        return data, None, "local"
    data, err = _fetch_r2_json(rel_name)
    return data, err, "r2"


# ── 线上 R2 数据源(生产权威) ──────────────────────────────────────────────────
# 迁云后(2026-09-12)这 4 类产物由云上 timer 生成并推 R2, 本机不再生成、gitignored、
# dev-sync 故意排除, 本机 static-site/data 只有旧残留(停 09-11)。deploy 校验必须查
# 线上 R2 版本, 校验的就是用户真实看到的数据(生产权威)。R2 拉取失败=显式 FAIL,
# 不允许「查不到」静默 PASS。
R2_DATA_BASE = "https://ss.fx8.store/data"   # CF 主站 data/ 前缀(CF Workers 反代 R2)
R2_USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                 "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


def _r2_ssl_context() -> ssl.SSLContext:
    """线上 R2 fetch 的 SSL 上下文: 优先 certifi CA; 无 certifi 时回退系统默认。

    参考 notify.py/_ssl_cafile 先例: 本地系统 python(3.11)默认 CA 链缺失会
    CERTIFICATE_VERIFY_FAILED, certifi 提供完整 CA 包; launchd/裸系统无 certifi
    时退化到系统默认(openssl 默认行为), 不强制 unverified(线上是 HTTPS 正规站)。"""
    if _certifi is not None:
        return ssl.create_default_context(cafile=_certifi.where())
    return ssl.create_default_context()


def _fetch_r2_json(rel_path: str, timeout: int = 20) -> tuple[object, str | None]:
    """拉取线上 R2 数据文件并解析 JSON，返回 (data, error_msg)。

    语义与 _load_json 对齐：成功 (data, None)；失败 (None, error_msg)。error_msg
    非空时**不得**静默当作通过（R2 拉不到 = 校验 FAIL，除非调用方明确按 404 缺失分支
    处理）。带浏览器 UA 防 CF 307 重定向；SSL 用 certifi/系统 CA。
    """
    url = f"{R2_DATA_BASE}/{rel_path.lstrip('/')}"
    req = urllib.request.Request(url, headers={"User-Agent": R2_USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_r2_ssl_context()) as resp:
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return None, f"R2 HTTP {e.code}: {url}"
    except urllib.error.URLError as e:
        return None, f"R2 拉取失败({type(e).__name__}): {url}: {e}"
    except Exception as e:  # noqa: BLE001
        return None, f"R2 拉取失败({type(e).__name__}): {url}: {e}"
    try:
        return json.loads(body), None
    except json.JSONDecodeError as e:
        return None, f"R2 JSON 解析失败: {url}: {e}"


def _today_str() -> str:
    """返回 YYYYMMDD 格式的今日日期（北京时间）。"""
    # datetime.now() 在本地 macOS 上是 CST，直接用
    return datetime.now().strftime("%Y%m%d")


def _days_ago(date_str: str) -> int | None:
    """解析 YYYYMMDD 日期字符串，返回距今天的天数（今日=0）。解析失败返回 None。"""
    try:
        d = datetime.strptime(date_str.strip(), "%Y%m%d")
        return (datetime.now() - d).days
    except (ValueError, AttributeError):
        return None


def _lag_trading_days(date_str: str) -> int | None:
    """解析 YYYYMMDD 日期字符串，返回「滞后交易日数」（最新交易日数据=0）。解析失败返回 None。

    口径(#235 F1, 2026-10-09)权威实现 = app.calendar.lag_trading_days(单一事实源,
    scripts/monitor_72h.sh 亦调用同款, 防两份实现漂移); 本函数只负责注入本进程「今日」
    (便于测试冻结时钟)+ app.calendar 不可用时 fail-safe 回退自然日(即原 _days_ago 行为)。
    见 docs/ops/235-f1-tradingday-caliber-design-20261009.md。
    """
    try:
        # 先例同款: check_signal_accum_nav_lag 亦在函数内 sys.path.insert + 借 app.calendar
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from app.calendar import lag_trading_days
    except Exception:  # noqa: BLE001  app.calendar 不可用 → 退自然日(旧行为)
        return _days_ago(date_str)
    return lag_trading_days(date_str, today=datetime.now().date())


def _get_nested(d: dict, *keys, default=None):
    """安全嵌套取值。"""
    cur = d
    for k in keys:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(k, default)
    return cur


# ── 校验项分级(2026-10-21, 部署闸门分级) ─────────────────────────────────────
# 病灶(云上实测 10-20/10-21): deploy.sh 对 check_data_integrity 的**任一** FAIL 都 exit,
# 而其中多项是「上游独立产物缺失/滞后」——deploy 既不能修复它, 它也不代表用户看到错数据。
# 结果=单项 FAIL 级联掐断整条链(R2 上传/备份/静态站同步/次日计划全部停摆), 两天 39 次零成功。
# 定级口径(每项必须能回答「用户会不会看到错数据」+「deploy 能不能修」):
#   阻断级(blocking): 数据由本部署链生成/校验, 错=用户直接看到错数据或页面断链。
#   告警级(alert-only): 上游独立进程产物(定时器/采集器自己生成并同步), 缺/滞后只让
#     次要展示降级(旧数据/少一段历史), deploy 重跑也修不了它; 应发告警让人工处置,
#     但不能拿整条部署链当人质(自锁)。
# 默认 = 阻断级(fail-safe): 新增校验项未显式定级时保持原有阻断力, 不被静默降级。
ALERT_ONLY_CHECKS = {
    # 上游定时器/R2 产物, deploy 不生成:
    "alert": "告警面板(云上 timer 推 R2); 滞后=面板旧, 不阻断其他数据上线",
    "notifications": "通知面板(云上 timer 推 R2); 同上",
    "schedule_stats": "内部监控统计(非用户展示); deploy 不生成",
    "nextday_plan": "次日计划由 nextday_plan_generator 22:30 独立生成并自传 R2; "
                    "deploy 不生成 ⇒ 阻断=自锁(10-21 实测)。缺失只让首页沿用昨日计划",
    "signal_kelly_day_snapshot": "同 nextday_plan 生成器同批产物; 旧快照=历史信号少一天, 可容忍",
    "a_fund_north_quarterly": "北向公募季度表(上游季度发布); 季初未发布=正常滞后, 非错数",
    "fund_index_daily": "指数日表(上游采集); 滞后=预估仓位降级展示, deploy 不修复",
    "fund_score": "公募评分表(上游 compute/export_fund_score); 滞后=评分卡旧值, 可降级",
    # ad_line 由 export 链(deploy 内)生成, 但数据源头是 DB/上游采集；上游滞后时 deploy
    # 重跑也修不了数据源 ⇒ 分级保留, 理由订正(2026-10-22 审查差集, 原写「deploy 不生成」失实)。
    "ad_line": "AD 线副图(export 链由 DB/上游生成; 上游滞后时 deploy 重跑也修不了源); "
              "滞后=副图旧, 不阻断主数据",
    "a_stock": "A股 1 年概览(上游日频); 滞后/缺段=该区块降级",
    "trade_sim_indices": "模拟指数对比(展示型衍生产物); 缺失不影响主功能",
    # board_etf_map_fresh(2026-11-13): build 失败时 deploy 按既定设计用旧版兜底+severe 告警
    # 一次(dedup 窗口内首响), 持续陈旧(如 11-11 19:30 起双源全挂 40h+)除此之外零可见。
    # 本检查挂在每轮 deploy 的 check_data_integrity 里, 陈旧期间每轮独立报警(独立 dedup key,
    # 6h 窗口), 让持续陈旧可见。定级=告警级: build 失败属上游数据源故障, deploy 重跑修不了,
    # 阻断级会掐断旧版兜底继续上线其他数据的既定设计(§23.7 不降级告警口径, 只加可见性)。
    "board_etf_map_fresh": "board_etf_map 新鲜度(行情源/build 故障时旧版兜底持续陈旧); "
                           "滞后>1 个交易日=FAIL 告警级, 每轮 deploy 独立报警",
    # etf_since_return 是 overview.json 的注入字段: 根因可为上游覆盖率不足或 deploy 注入
    # 失败(混合), 分级保留但理由写清(2026-10-22 审查差集, 原「展示型衍生产物」不精确)。
    "etf_since_return": "ETF 至今收益统计(overview 注入字段; 根因混合: 上游覆盖率不足 / "
                        "deploy 注入失败); 缺失只让走势卡少一列, 不阻断主数据",
    "etf_hist": "ETF 全史 K 产物(独立导出/R2 前缀); 缺失=历史图少段, deploy 不重建",
    # fund_nav 必须保持阻断级(2026-10-22 审查 BLOCK-1 回退):
    #   docs/ops/deploy-fundnav-selfheal-20261013.md:6-7 用户明确拍板「保留 fund_nav FAIL
    #   阻断全站 deploy」, 「按产物隔离/降级为不阻断」已被否。且 check_fund_nav 还包含
    #   DB↔产物逐位不一致 / DB 整日全 NULL / 覆盖率<98% 的正确性维度(::1600-1665),
    #   不是「缺文件只让图少段」; deploy 也有重建能力(fund_nav_selfheal.sh 重出 nav_bucket)。
    #   ⇒ 刻意**不**在此清单中, grade_of 默认阻断(见 deploy.sh 自愈门)。
    # changelog_current_version 必须保持阻断级(2026-10-22 审查建议项):
    #   原 docstring(::2095-2131)明写「FAIL 阻断上线, 强制改码补条目」; 放宽 = 策略变更,
    #   本批不擅自降级, 待用户单独拍板。
}

BLOCKING_GRADE = "blocking"
ALERT_ONLY_GRADE = "alert-only"


def grade_of(name: str) -> str:
    """校验项定级: 显式告警级清单之外一律阻断级(默认不降级)。"""
    return ALERT_ONLY_GRADE if name in ALERT_ONLY_CHECKS else BLOCKING_GRADE


# ── 校验结果 ──────────────────────────────────────────────────────────────────
class CheckResult:
    """单个校验函数的返回结果。"""
    OK = "ok"
    WARN = "warn"
    FAIL = "fail"

    def __init__(self, name: str, status: str, msg: str = "", detail: str = ""):
        self.name = name
        self.status = status
        self.msg = msg
        self.detail = detail
        self.grade = grade_of(name)

    @property
    def blocking(self) -> bool:
        return self.grade == BLOCKING_GRADE

    def __repr__(self):
        return f"CheckResult({self.name!r}, {self.status!r}, {self.msg!r})"


def _ok(name: str, msg: str = "") -> CheckResult:
    return CheckResult(name, CheckResult.OK, msg)


def _warn(name: str, msg: str) -> CheckResult:
    return CheckResult(name, CheckResult.WARN, msg)


def _fail(name: str, msg: str) -> CheckResult:
    return CheckResult(name, CheckResult.FAIL, msg)


# ── 11 个校验函数 ─────────────────────────────────────────────────────────────

def check_board_etf_map(repo_data_dir: Path) -> CheckResult:
    """校验 board_etf_map.json：空数组占比（"全部无 ETF"事故拦截）。

    事故场景：etf_index_map.json 丢失 -> build_board_etf_map.py 无法自动采集 ->
    broad 指数(sh/sz/sz50/hs300...)全空 -> 空数组占比飙到 37%+。

    阈值：
    - >=80% 空 = FAIL（近全空，事故级）
    - >=30% 空 = WARN（broad 指数全空，etf_index_map 缺失级）
    """
    name = "board_etf_map"
    path = repo_data_dir / "board_etf_map.json"
    data, err = _load_json(path)
    if err:
        return _fail(name, err)

    if not isinstance(data, dict):
        return _fail(name, f"board_etf_map.json 不是 dict: {type(data).__name__}")

    # 排除 _meta 等非指数键
    index_keys = [k for k in data if not k.startswith("_")]
    if not index_keys:
        return _fail(name, "board_etf_map.json 无指数条目（仅 _meta）")

    empty_count = sum(1 for k in index_keys if not data[k])
    ratio = empty_count / len(index_keys)

    # broad 指数全空检查
    broad_empty = [k for k in BROAD_INDICES if k in data and not data[k]]
    broad_present = [k for k in BROAD_INDICES if k in data]

    if ratio >= BOARD_ETF_EMPTY_FAIL_RATIO:
        return _fail(name, f"空数组占比 {ratio:.1%} ({empty_count}/{len(index_keys)}) >= "
                      f"{BOARD_ETF_EMPTY_FAIL_RATIO:.0%}，近全空（事故级）")
    # broad 核心宽基指数全空 = FAIL（2026-08-06 升级：原仅 WARN 不阻断致 14 宽基全空事故上线）。
    # 事故根因：etf_index_map.json 缺失 -> build_board_etf_map.py 静默退化全空 -> broad 8 指数全空。
    # 现升级 FAIL 让 --deploy-mode 阻断 deploy，防静默覆盖线上 map。
    if broad_empty and len(broad_empty) == len(broad_present):
        return _fail(name, f"broad 核心宽基指数全空 {broad_empty}（{len(broad_empty)}/{len(broad_present)}"
                      f" present），etf_index_map.json 缺失或 build_board_etf_map.py 兜底失败")
    if ratio >= BOARD_ETF_EMPTY_WARN_RATIO:
        return _warn(name, f"空数组占比 {ratio:.1%} ({empty_count}/{len(index_keys)}) >= "
                     f"{BOARD_ETF_EMPTY_WARN_RATIO:.0%}")

    return _ok(name, f"空数组占比 {ratio:.1%} ({empty_count}/{len(index_keys)})")


# board_etf_map 新鲜度滞后阈值(交易日): >1 个交易日 = FAIL(告警级)。依据(2026-11-13
# 双源全挂 RCA): map 停在 11-11 18:53, deploy 每轮失败但旧版兜底设计正确继续上线,
# 唯一告警只在 dedup 窗口首响 → 40h+ 持续陈旧零可见。正常态 deploy 盘后跑, date 应=最新交易日(=0)。
BOARD_ETF_MAP_MAX_LAG_TRADING_DAYS = 1


def check_board_etf_map_fresh(repo_data_dir: Path) -> CheckResult:
    """校验 board_etf_map.json 新鲜度(2026-11-13 双源全挂 40h 零可见教训)。

    口径: 数据日期 = _meta.date(YYYYMMDD, build_board_etf_map.py 2026-11-13 起写入;
    旧版产物无该字段 → 退 mtime 兜底, 一次性过渡), 滞后交易日数(权威=app.calendar
    lag_trading_days, 不可用退自然日 fail-safe) > 1 → FAIL 告警级。
    挂每轮 deploy 的 check_data_integrity → 陈旧期间每轮独立报警, 不只首响一次。
    """
    name = "board_etf_map_fresh"
    path = repo_data_dir / "board_etf_map.json"
    data, err = _load_json(path)
    if err:
        return _fail(name, err)
    date_str = ""
    date_src = "_meta.date"
    if isinstance(data, dict) and isinstance(data.get("_meta"), dict):
        date_str = str(data["_meta"].get("date") or "").strip()
    if not date_str:
        # 过渡兜底: 旧版产物(2026-11-13 前)无 _meta.date → 用文件 mtime(11-11 事故期间
        # 三副本 mtime 均停在 11-11 18:53, 可用; 首次成功重建后即有 _meta.date)
        try:
            date_str = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y%m%d")
        except OSError:
            return _fail(name, "board_etf_map.json 无 _meta.date 且 mtime 不可读, 无法判新鲜度")
        date_src = "mtime"
    lag = _lag_trading_days(date_str)
    if lag is None:
        return _fail(name, f"board_etf_map 数据日期({date_src})格式异常: {date_str}")
    if lag > BOARD_ETF_MAP_MAX_LAG_TRADING_DAYS:
        return _fail(name, f"board_etf_map 数据日期滞后 {lag} 个交易日(> "
                          f"{BOARD_ETF_MAP_MAX_LAG_TRADING_DAYS}, {date_src}={date_str}): "
                          f"行情源/ build 故障, 旧版兜底持续陈旧, 须人工处置(看 deploy 日志定位失败源)")
    if lag == BOARD_ETF_MAP_MAX_LAG_TRADING_DAYS:
        return _warn(name, f"board_etf_map 数据日期滞后 1 个交易日({date_src}={date_str})")
    return _ok(name, f"数据日期={date_str}({date_src}, 滞后 {lag} 个交易日)")


def check_overview(data_dir: Path) -> CheckResult:
    """校验 overview.json：date 字段是今日（或最近交易日）。"""
    name = "overview"
    path = data_dir / "overview.json"
    data, err = _load_json(path)
    if err:
        return _fail(name, err)
    if not isinstance(data, dict):
        return _fail(name, f"overview.json 不是 dict: {type(data).__name__}")

    date_str = data.get("date")
    if not date_str:
        return _fail(name, "overview.json 无 date 字段")

    days = _days_ago(date_str)
    if days is None:
        return _fail(name, f"overview.json date 格式异常: {date_str}")
    if days > STALE_DAYS_FAIL:
        return _fail(name, f"overview.json date={date_str} 滞后 {days} 天 > {STALE_DAYS_FAIL} 天")
    if days > STALE_DAYS_WARN:
        return _warn(name, f"overview.json date={date_str} 滞后 {days} 天 > {STALE_DAYS_WARN} 天")

    return _ok(name, f"date={date_str} (滞后 {days} 天)")


# 首页 9 张情绪卡 score_id（与 overview today.scores 消费点一致，见 app/queries.py overview()）
EMOTION_SCORE_IDS = [
    "a_sentiment", "cross_market", "fear_greed",
    "sentiment_sz50", "sentiment_hs300", "sentiment_csi500",
    "sentiment_csi1000", "sentiment_cyb", "sentiment_kc50",
]


def check_sentiment_card_date(data_dir: Path) -> CheckResult:
    """校验首页情绪卡「当前值」date 与 sentiment 序列末尾 date 一致（§22 一致性扩展）。

    事故场景(2026-08-18)：overview today.scores 单一锚定 a_sentiment -> a_sentiment 缺当日
    (width 采集 ImportError)时 9 卡全停 T-1，而 sentiment-1y/6m 逐 score_id 取 max 已有当日
    -> 用户看到「弹窗读到 818、卡片读到 817」不一致。本校验对每张情绪卡比对：
    overview.today.scores.<id>.date == sentiment-1y.json.<id> 数组末尾 date。
    任一不一致 = FAIL 阻断上线（防「文件有最新、当前值停旧」再犯）。
    """
    name = "sentiment_card_date"
    ov, ov_err = _load_json(data_dir / "overview.json")
    if ov_err:
        return _fail(name, f"无法读 overview.json: {ov_err}")
    if not isinstance(ov, dict):
        return _fail(name, "overview.json 不是 dict")
    today = ov.get("today") if isinstance(ov.get("today"), dict) else {}
    ov_scores = today.get("scores") if isinstance(today.get("scores"), dict) else {}

    s1y, s1y_err = _load_json(data_dir / "sentiment-1y.json")
    if s1y_err:
        return _fail(name, f"无法读 sentiment-1y.json: {s1y_err}")
    if not isinstance(s1y, dict):
        return _fail(name, "sentiment-1y.json 不是 dict")

    mism = []
    for sid in EMOTION_SCORE_IDS:
        os_ = ov_scores.get(sid)
        if not (isinstance(os_, dict) and os_.get("date")):
            # 该卡未出现在 overview（数据层异常，非本校验比对范围），跳过避免误报
            continue
        ov_date = str(os_["date"])
        seq = s1y.get(sid)
        if not (isinstance(seq, list) and seq):
            mism.append(f"{sid}: overview 卡 date={ov_date} 但 sentiment-1y 无序列")
            continue
        last = seq[-1]
        last_date = last.get("date") if isinstance(last, dict) else None
        if last_date is None:
            continue
        if str(last_date) != ov_date:
            mism.append(f"{sid}: overview.today.scores.date={ov_date} != sentiment-1y 末尾={last_date}")

    if mism:
        return _fail(name, "情绪卡当前值 date 与 sentiment 序列末尾不一致(文件已有最新但当前值停旧): "
                           + "; ".join(mism))
    return _ok(name, f"{len(EMOTION_SCORE_IDS)} 张情绪卡 date 与 sentiment-1y 末尾一致")


def check_boot(data_dir: Path) -> CheckResult:
    """校验 boot.json：overview.date 与 overview.json.date 一致（"成交额显示昨日值"事故拦截）。

    事故场景：boot.json 盘中不重新生成 -> 嵌的 overview 是昨夜旧版 ->
    前端 fetchBoot 缓存旧 overview -> 成交额卡显示昨日值。
    """
    name = "boot"
    path = data_dir / "boot.json"
    data, err = _load_json(path)
    if err:
        return _fail(name, err)
    if not isinstance(data, dict):
        return _fail(name, f"boot.json 不是 dict: {type(data).__name__}")

    # boot.json 的 overview.date
    boot_overview = data.get("overview")
    if not isinstance(boot_overview, dict):
        return _fail(name, "boot.json 无 overview 字段或不是 dict")
    boot_date = boot_overview.get("date")
    if not boot_date:
        return _fail(name, "boot.json overview 无 date 字段")

    # overview.json 的 date
    ov_path = data_dir / "overview.json"
    ov_data, ov_err = _load_json(ov_path)
    if ov_err:
        return _fail(name, f"无法读取 overview.json 做比对: {ov_err}")
    ov_date = ov_data.get("date") if isinstance(ov_data, dict) else None
    if not ov_date:
        return _fail(name, "overview.json 无 date 字段，无法比对")

    if boot_date != ov_date:
        return _fail(name, f"boot.overview.date={boot_date} != overview.json.date={ov_date}"
                     f"（boot.json 嵌旧版 overview，成交额卡会显示昨日值）")

    # generated_at 检查（WARN 级）
    generated_at = _get_nested(data, "_meta", "generated_at", default="")
    return _ok(name, f"boot.overview.date={boot_date} == overview.date={ov_date}"
               f"{f', generated_at={generated_at}' if generated_at else ''}")


def check_intraday_fresh(data_dir: Path) -> CheckResult:
    """校验 intraday_snapshot.json：amount_forecast 不爆炸（"9.52 万亿/15 万亿"事故拦截）。

    事故场景：预估算法 bug -> amount_forecast 算出 95200 亿(9.52 万亿)或 150000 亿(15 万亿)。
    正常 A 股全天成交额 0.5-3 万亿，盘中预估 >5 万亿必为 bug。
    """
    name = "intraday_fresh"
    path = data_dir / "intraday_snapshot.json"
    data, err = _load_json(path)
    if err:
        return _fail(name, err)
    if not isinstance(data, dict):
        return _fail(name, f"intraday_snapshot.json 不是 dict: {type(data).__name__}")

    amount_forecast = data.get("amount_forecast")
    if amount_forecast is None:
        # 盘后收盘轮可能无 amount_forecast，不算 fail
        is_closed = data.get("is_closed")
        if is_closed:
            return _ok(name, "盘后 is_closed=True，无 amount_forecast（正常）")
        return _warn(name, "盘中 is_closed=False 但无 amount_forecast 字段")

    try:
        af = float(amount_forecast)
    except (ValueError, TypeError):
        return _fail(name, f"amount_forecast 不是数字: {amount_forecast!r}")

    if af > AMOUNT_FORECAST_FAIL:
        return _fail(name, f"amount_forecast={af:.2f} 亿 > {AMOUNT_FORECAST_FAIL} 亿"
                     f"（异常爆炸，9.52 万亿/15 万亿事故）")

    collected_at = data.get("collected_at", "")
    return _ok(name, f"amount_forecast={af:.2f} 亿, collected_at={collected_at}")


def check_alert(data_dir: Path) -> CheckResult:
    """校验 alert.json：date 字段存在且不太旧。

    数据源=线上 R2(生产权威)：迁云后 alert.json 由云上 timer 生成并推 R2，本机
    static-site/data 只有旧残留(停 09-11)，deploy 校验查线上用户真实看到的数据。
    """
    name = "alert"
    data, err = _fetch_r2_json("alert.json")
    if err:
        return _fail(name, err)
    if not isinstance(data, dict):
        return _fail(name, f"alert.json 不是 dict: {type(data).__name__}")

    date_str = data.get("date")
    if not date_str:
        return _fail(name, "alert.json 无 date 字段")

    # alert 是盘后日频，允许滞后 1 天（盘前 alert 还是昨日盘后的）
    days = _lag_trading_days(date_str)
    if days is None:
        return _warn(name, f"alert.json date 格式异常: {date_str}")
    if days > STALE_DAYS_FAIL:
        return _fail(name, f"alert.json date={date_str} 滞后 {days} 交易日 > {STALE_DAYS_FAIL} 交易日")
    if days > STALE_DAYS_WARN + 1:  # alert 允许多 1 天
        return _warn(name, f"alert.json date={date_str} 滞后 {days} 交易日")

    return _ok(name, f"date={date_str} (滞后 {days} 交易日)")


def check_notifications(data_dir: Path) -> CheckResult:
    """校验 notifications.json：date 字段存在且是今日。

    数据源=线上 R2(生产权威)：迁云后 notifications.json 由云上 timer 生成并推 R2，
    本机 static-site/data 只有旧残留(停 09-11)，deploy 校验查线上用户真实看到的数据。
    """
    name = "notifications"
    data, err = _fetch_r2_json("notifications.json")
    if err:
        return _fail(name, err)
    if not isinstance(data, dict):
        return _fail(name, f"notifications.json 不是 dict: {type(data).__name__}")

    date_str = data.get("date")
    if not date_str:
        return _fail(name, "notifications.json 无 date 字段")

    days = _lag_trading_days(date_str)
    if days is None:
        return _fail(name, f"notifications.json date 格式异常: {date_str}")
    if days > STALE_DAYS_FAIL:
        return _fail(name, f"notifications.json date={date_str} 滞后 {days} 交易日 > {STALE_DAYS_FAIL} 交易日")
    if days > 1:
        return _warn(name, f"notifications.json date={date_str} 滞后 {days} 交易日")

    return _ok(name, f"date={date_str} (滞后 {days} 交易日)")


def check_schedule_stats(data_dir: Path) -> CheckResult:
    """校验 schedule_stats.json：是 list 且非空，每项有 task/last_run 字段。"""
    name = "schedule_stats"
    path = data_dir / "schedule_stats.json"
    data, err = _load_json(path)
    if err:
        return _fail(name, err)
    if not isinstance(data, list):
        return _fail(name, f"schedule_stats.json 不是 list: {type(data).__name__}")
    if not data:
        return _fail(name, "schedule_stats.json 是空 list")

    required_keys = {"task", "last_run", "last_exit"}
    missing = []
    for i, item in enumerate(data):
        if not isinstance(item, dict):
            missing.append(f"item[{i}] 不是 dict")
            continue
        if not required_keys.issubset(item.keys()):
            missing.append(f"item[{i}] 缺字段: {required_keys - set(item.keys())}")
    if missing:
        return _warn(name, f"部分条目字段缺失: {'; '.join(missing[:3])}")

    return _ok(name, f"{len(data)} 个任务条目")


def check_fund_score(data_dir: Path) -> CheckResult:
    """校验 fund_score.json：date 存在、新鲜度达标且数量 >= FUND_SCORE_MIN_COUNT。

    #437a（2026-12-25）：数量下限 —— 此前只判 count>0，「200 只/1800 只」这类评分塌陷
    或导出截断能静默过关。fund_score 属 ALERT_ONLY_CHECKS（告警级），此处 _fail 只发告警
    不阻断部署（deploy.sh rc=3 继续），与「评分卡降级可容忍、塌陷必须可见」的定级一致。
    """
    name = "fund_score"
    path = data_dir / "fund_score.json"
    data, err = _load_json(path)
    if err:
        return _fail(name, err)
    if not isinstance(data, dict):
        return _fail(name, f"fund_score.json 不是 dict: {type(data).__name__}")

    date_str = data.get("date")
    if not date_str:
        return _fail(name, "fund_score.json 无 date 字段")

    days = _days_ago(date_str)
    if days is None:
        return _warn(name, f"fund_score.json date 格式异常: {date_str}")
    if days > STALE_DAYS_FAIL:
        return _fail(name, f"fund_score.json date={date_str} 滞后 {days} 天 > {STALE_DAYS_FAIL} 天")
    if days > STALE_DAYS_WARN:
        return _warn(name, f"fund_score.json date={date_str} 滞后 {days} 天（日频数据）")

    count = data.get("count", 0)
    if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
        return _fail(name, f"fund_score.json count={count}（无基金数据/计数非法, 疑似评分塌陷; "
                           f"下限 {FUND_SCORE_MIN_COUNT}）")
    if count < FUND_SCORE_MIN_COUNT:
        return _fail(name, f"fund_score.json count={count} < 数量下限 {FUND_SCORE_MIN_COUNT}"
                           f"（疑似评分塌陷/导出截断; 云上实测正常 2000）")

    return _ok(name, f"date={date_str}, count={count} (滞后 {days} 天)")


def check_ad_line(data_dir: Path) -> CheckResult:
    """校验 ad_line.json：data list 非空，最后日期不太旧。"""
    name = "ad_line"
    path = data_dir / "ad_line.json"
    data, err = _load_json(path)
    if err:
        return _fail(name, err)
    if not isinstance(data, dict):
        return _fail(name, f"ad_line.json 不是 dict: {type(data).__name__}")

    data_list = data.get("data")
    if not isinstance(data_list, list) or not data_list:
        return _fail(name, "ad_line.json 无 data list 或为空")

    last = data_list[-1]
    if not isinstance(last, dict):
        return _warn(name, f"ad_line.json data[-1] 不是 dict: {type(last).__name__}")

    date_str = last.get("date", "")
    days = _lag_trading_days(date_str)
    if days is None:
        return _warn(name, f"ad_line.json 最后日期格式异常: {date_str}")
    if days > STALE_DAYS_FAIL:
        return _fail(name, f"ad_line.json 最后日期={date_str} 滞后 {days} 交易日 > {STALE_DAYS_FAIL} 交易日")
    if days > STALE_DAYS_WARN:
        return _warn(name, f"ad_line.json 最后日期={date_str} 滞后 {days} 交易日（日频盘后数据）")

    return _ok(name, f"{len(data_list)} 条, 最后={date_str} (滞后 {days} 交易日)")


def check_a_stock(data_dir: Path) -> CheckResult:
    """校验 a-stock-1y.json：有 metrics + indices 结构。"""
    name = "a_stock"
    path = data_dir / "a-stock-1y.json"
    data, err = _load_json(path)
    if err:
        return _fail(name, err)
    if not isinstance(data, dict):
        return _fail(name, f"a-stock-1y.json 不是 dict: {type(data).__name__}")

    metrics = data.get("metrics")
    indices = data.get("indices")
    if not isinstance(metrics, dict):
        return _fail(name, "a-stock-1y.json 无 metrics dict")
    if not isinstance(indices, dict):
        return _fail(name, "a-stock-1y.json 无 indices dict")

    # 检查 a_amount 的最后日期
    a_amount = metrics.get("a_amount")
    if isinstance(a_amount, dict) and isinstance(a_amount.get("data"), list) and a_amount["data"]:
        last_date = a_amount["data"][-1].get("date", "") if isinstance(a_amount["data"][-1], dict) else ""
        days = _lag_trading_days(last_date)
        if days is not None and days > STALE_DAYS_FAIL:
            return _fail(name, f"a_amount 最后日期={last_date} 滞后 {days} 交易日 > {STALE_DAYS_FAIL} 交易日")
        if days is not None and days > STALE_DAYS_WARN:
            return _warn(name, f"a_amount 最后日期={last_date} 滞后 {days} 交易日")

    return _ok(name, f"metrics={len(metrics)} 项, indices={len(indices)} 项")


def check_etf_index_map(repo_data_dir: Path) -> CheckResult:
    """校验 etf_index_map.json：文件存在（build_board_etf_map.py 的数据源）。

    事故场景：etf_index_map.json 丢失 -> build_board_etf_map.py 无法自动采集 ->
    broad 指数 ETF 全空 -> 前端 ETF 联动 tag 不渲染。
    """
    name = "etf_index_map"
    path = repo_data_dir / "etf_index_map.json"
    if not path.exists():
        return _warn(name, f"etf_index_map.json 不存在: {path}（broad 指数 ETF 会全空，"
                     f"build_board_etf_map.py 退化为关键词匹配）")

    data, err = _load_json(path)
    if err:
        return _warn(name, err)
    if isinstance(data, list):
        return _ok(name, f"{len(data)} 只 ETF")
    if isinstance(data, dict):
        return _ok(name, f"{len(data)} 条 ETF 映射")
    return _warn(name, f"etf_index_map.json 结构异常: {type(data).__name__}")


def check_signal_kelly_backtest(data_dir: Path) -> CheckResult:
    """校验 signal_kelly_backtest.json：象限×5周期×N模式组合完整(模式集动态读 config.sell_modes)。

    事故场景：脚本异常/ETF价格缺失 -> quadrants 为空或组合不完整 -> 前端 lab tab 全空。
    象限数随版本演进(7->16, 2026-08-09 加信号类型4+指数大类5)，动态计算非硬编码。
    """
    name = "signal_kelly_backtest"
    path = data_dir / "signal_kelly_backtest.json"
    data, err = _load_json(path)
    if err:
        return _warn(name, err)  # 首次部署前文件不存在，WARN 不阻断
    if not isinstance(data, dict):
        return _fail(name, f"signal_kelly_backtest.json 不是 dict: {type(data).__name__}")

    quadrants = data.get("quadrants")
    if not isinstance(quadrants, dict):
        return _fail(name, "无 quadrants 字段或不是 dict")

    # 16 象限: 同步 QUADRANT_META (scripts/signal_kelly_backtest.py L71)，新增象限时此处同步
    expected_quads = {
        "rating_high", "rating_mid", "rating_low",                       # 评级档 (3)
        "etf_strong", "etf_related", "etf_approx", "etf_has_track",      # ETF 跟踪档 (4)
        "sig_main", "sig_aux", "sig_special", "sig_backup",              # 信号类型 (4)
        "mkt_a", "mkt_hk", "mkt_global", "mkt_industry", "mkt_concept",  # 指数大类 (5)
    }
    missing = expected_quads - set(quadrants.keys())
    if missing:
        return _fail(name, f"缺少象限: {missing}")

    # 期望卖出模式集合: 动态读 config.sell_modes (A-F 固定规则 + G/H/I 信号驱动, 2026-08-10 加 G/H/I)。
    # 加新模式时后端 SELL_MODES 加即可, 此处自动适配, 不再硬编码 A-F。
    expected_modes = set((data.get("config") or {}).get("sell_modes", {}).keys())
    if not expected_modes:
        expected_modes = {"A", "B", "C", "D", "E", "F", "G", "H", "I"}

    # 验证 所有象限×5周期×N模式组合完整 + 非零象限有样本
    total_n = 0
    empty_quads = []
    n_quads = 0
    for qk, qv in quadrants.items():
        if not isinstance(qv, dict) or "periods" not in qv:
            return _fail(name, f"象限 {qk} 结构异常")
        n_quads += 1
        periods = qv["periods"]
        if not isinstance(periods, dict) or set(periods.keys()) != {"y1", "y3", "y5", "y10", "all"}:
            return _fail(name, f"象限 {qk} 周期不完整: {set(periods.keys()) if isinstance(periods, dict) else 'N/A'}")
        for pk, pv in periods.items():
            if not isinstance(pv, dict) or set(pv.keys()) != expected_modes:
                return _fail(name, f"象限 {qk} 周期 {pk} 模式不完整")
            for mk, mv in pv.items():
                if isinstance(mv, dict) and "n" in mv:
                    total_n += mv["n"]
        # all 周期 A 模式样本数
        n_all_a = _get_nested(qv, "periods", "all", "A", "n", default=0)
        if n_all_a == 0:
            empty_quads.append(qk)

    if total_n == 0:
        return _fail(name, "所有象限所有组合样本数=0（脚本异常或数据缺失）")

    n_combos = n_quads * 5 * len(expected_modes)
    msg = f"{n_quads}象限×5周期×{len(expected_modes)}模式={n_combos}组合完整, all/A 总样本={total_n}"
    if empty_quads:
        msg += f", 零样本象限: {empty_quads}"
    return _ok(name, msg)


def check_signal_kelly_backtest_sdc(data_dir: Path) -> CheckResult:
    """校验 signal_kelly_backtest_sdc.json（#91 当日收盘对比档, 2026-09-06）。

    该产物为凯利页「买入口径→当日收盘」对比档, 独立于默认 NDO(次日开盘)回测。
    设计内可缺(WARN): SDC 生成失败不阻塞 export(对比档可选展示), 老环境/首部署无此文件正常。
    存在即校验: ①config.buy_price_basis==signal_day_close(防切错 env 或复制错产物)
    ②quadrants 16 象限+5周期+模式集完整(与 NDO 校验同语义)。
    """
    name = "signal_kelly_backtest_sdc"
    path = data_dir / "signal_kelly_backtest_sdc.json"
    if not path.exists():
        return _warn(name, "signal_kelly_backtest_sdc.json 不存在(#91 对比档设计内可缺, 前端回退默认口径)")
    data, err = _load_json(path)
    if err:
        return _fail(name, err)
    if not isinstance(data, dict) or not isinstance(data.get("quadrants"), dict):
        return _fail(name, "quadrants 缺失或不是 dict")

    basis = (data.get("config") or {}).get("buy_price_basis")
    if basis != "signal_day_close":
        return _fail(name, f"config.buy_price_basis={basis!r}, 期望 signal_day_close(疑似切错 env 或复制错产物)")

    expected_quads = {
        "rating_high", "rating_mid", "rating_low", "etf_strong", "etf_related",
        "etf_approx", "etf_has_track", "sig_main", "sig_aux", "sig_special",
        "sig_backup", "mkt_a", "mkt_hk", "mkt_global", "mkt_industry", "mkt_concept",
    }
    quads = data["quadrants"]
    missing = expected_quads - set(quads.keys())
    if missing:
        return _fail(name, f"缺少象限: {missing}")
    expected_modes = set((data.get("config") or {}).get("sell_modes", {}).keys()) or {"A", "B", "C", "D", "E", "F", "G", "H", "I"}
    total_n = 0
    for qk, qv in quads.items():
        periods = qv.get("periods") if isinstance(qv, dict) else None
        if not isinstance(periods, dict) or set(periods.keys()) != {"y1", "y3", "y5", "y10", "all"}:
            return _fail(name, f"象限 {qk} 周期不完整")
        for pk, pv in periods.items():
            if not isinstance(pv, dict) or set(pv.keys()) != expected_modes:
                return _fail(name, f"象限 {qk} 周期 {pk} 模式不完整")
            for mk, mv in pv.items():
                if isinstance(mv, dict) and "n" in mv:
                    total_n += mv["n"]
    if total_n == 0:
        return _fail(name, "所有象限所有组合样本数=0(#91 对比档数据异常)")
    return _ok(name, f"{len(quads)}象限×5周期×{len(expected_modes)}模式完整, buy_price_basis=signal_day_close, all/A 总样本={total_n}")


def check_trade_sim_indices(data_dir: Path) -> CheckResult:
    """校验 trade_sim_indices.json：存在 + 非滞后（trade_sim JSON 无调度致滞后拦截）。

    事故场景：simulate_trade --all 无自动调度 -> trade_sim JSON 停在旧日期 ->
    前端走势卡/策略实验室读旧回测数据。文件内容是 index_id 字符串列表无 date 字段，
    用文件 mtime 判断滞后。
    """
    name = "trade_sim_indices"
    path = data_dir / "trade_sim_indices.json"
    data, err = _load_json(path)
    if err:
        return _fail(name, err)
    if not isinstance(data, list):
        return _fail(name, f"trade_sim_indices.json 不是 list: {type(data).__name__}")
    if not data:
        return _fail(name, "trade_sim_indices.json 是空 list（无回测品种）")

    # mtime 滞后校验（list 内容是 index_id 字符串，无 date 字段，用文件 mtime）
    try:
        mtime_dt = datetime.fromtimestamp(path.stat().st_mtime)
        days = _lag_trading_days(mtime_dt.strftime("%Y%m%d"))
        if days is None:  # strftime 恒合法, 纯防御(保持原自然日回退)
            days = (datetime.now() - mtime_dt).days
    except OSError as e:
        return _warn(name, f"无法读取文件 mtime: {e}")
    if days > STALE_DAYS_FAIL:
        return _fail(name, f"trade_sim_indices.json mtime 滞后 {days} 交易日 > {STALE_DAYS_FAIL} 交易日"
                     f"（trade_sim JSON 无调度，回测数据过期）")
    if days > STALE_DAYS_WARN:
        return _warn(name, f"trade_sim_indices.json mtime 滞后 {days} 交易日 > {STALE_DAYS_WARN} 交易日")
    return _ok(name, f"{len(data)} 个品种, mtime 滞后 {days} 交易日")


def check_etf_since_return(data_dir: Path) -> CheckResult:
    """校验 overview.json signals_today etfs 的 etf_since_return 非 null 占比。

    事故场景：后端注入失败 -> 走势卡 ETF 至今盈亏全 null。
    口径修正(2026-08-13)：排除"今日信号"设计 null —— 信号日 == 最新信号日 sig_dates[0] 的
    行无"至今"语义，queries.py 对今日信号(sig_dates[0])恒置 None，属设计非事故。分母只算
    "应有值"行（非今日信号），防止把设计 null 误算进事故拦截。真事故拦截不放松：注入全 null
    时非今日信号行仍全 null -> 占比 0% -> 仍 FAIL。
    2026-09-16 修复：旧口径用 score_date(overview.json 顶层 date=last_trading_day())，与
    queries.py 实际 null 化的 sig_dates[0](signals 内最新信号日) 会差 1 天(信号日落后一日/
    次日凌晨自愈窗口无当日信号)，导致"今日信号"整片设计 null 被误计入分母 -> 占比假性跌破
    90% 阻断 deploy（#35）。改用 signals 内最新信号日，与 queries.py sig_dates[0] 对齐。
    """
    name = "etf_since_return"
    path = data_dir / "overview.json"
    data, err = _load_json(path)
    if err:
        return _fail(name, err)
    if not isinstance(data, dict):
        return _fail(name, f"overview.json 不是 dict: {type(data).__name__}")

    signals = data.get("signals_today")
    if not isinstance(signals, list):
        return _warn(name, "overview.json 无 signals_today list")

    # 今日信号(信号日==最新信号日 sig_dates[0])无"至今"语义，设计 null 不计入分母（对齐 queries.py）
    # 2026-09-16 修复：旧口径用 score_date(顶层 date=last_trading_day())，与 queries.py 实际
    # null 化的 sig_dates[0] 会差 1 天 -> 今日信号整片设计 null 被误计入分母（#35）。
    _sig_dates = [s.get("date") for s in signals if isinstance(s, dict) and s.get("date")]
    latest_sig_date = max(_sig_dates) if _sig_dates else data.get("date")
    total = 0
    nonnull = 0
    for s in signals:
        if not isinstance(s, dict):
            continue
        # signals 无任何日期时无法识别今日信号 -> 按旧口径全量统计（保守，不放松）
        if latest_sig_date is not None and s.get("date") == latest_sig_date:
            continue
        etfs = s.get("etfs")
        if not isinstance(etfs, list):
            continue
        for e in etfs:
            if isinstance(e, dict) and e.get("code"):
                total += 1
                if e.get("etf_since_return") is not None:
                    nonnull += 1

    if total == 0:
        return _warn(name, "signals_today 中无 ETF 条目（无法计算占比）")

    ratio = nonnull / total
    if ratio < ETF_SINCE_RETURN_FAIL_RATIO:
        return _fail(name, f"etf_since_return 非 null 占比 {ratio:.1%} ({nonnull}/{total}) < "
                     f"{ETF_SINCE_RETURN_FAIL_RATIO:.0%}（后端注入失败，走势卡 ETF 至今盈亏全 null）")
    if ratio < ETF_SINCE_RETURN_WARN_RATIO:
        return _warn(name, f"etf_since_return 非 null 占比 {ratio:.1%} ({nonnull}/{total}) < "
                     f"{ETF_SINCE_RETURN_WARN_RATIO:.0%}")
    return _ok(name, f"非 null 占比 {ratio:.1%} ({nonnull}/{total})")


def _db_candidates(db_name: str) -> list[Path]:
    """候选主库路径: 单一数据根 pick_repo.data_root()(#384 批4 收敛重复候选列表)。

    原实现自建「env REPO/GIT_REPO + mac 硬编码 trade-data/trade」候选, 把代码仓
    (陈旧镜像)也当数据候选;现统一委托 data_root(): env REPO(读侧守卫) → 布局派生。
    云上单仓(REPO=GIT_REPO)与 mac 双仓行为均不变;无 env 时按布局确定性推导, 不猜日期。
    """
    p = data_root() / "data" / db_name
    return [p]


def _find_sentiment_db() -> Path | None:
    """定位主库 sentiment.db（daily_metric 写入端同库）。

    env REPO/GIT_REPO 优先(单仓/双仓主库), 回退 macOS 本机 trade-data/trade 镜像。找不到返回 None。
    """
    for c in _db_candidates("sentiment.db"):
        if c.exists():
            return c
    return None


def _find_stock_db() -> Path | None:
    """定位 stock_daily.db（mootdx_daily_raw + fapi_daily_raw 同库）。

    env REPO/GIT_REPO 优先(单仓/双仓主库), 回退 macOS 本机 trade-data/trade 镜像。找不到返回 None。
    """
    for c in _db_candidates("stock_daily.db"):
        if c.exists():
            return c
    return None


def _find_etf_db() -> Path | None:
    """定位主库 etf_national_team.db（accum_nav 写入端同库，回测 _get_etf_db_path 同优先）。

    env REPO/GIT_REPO 优先(单仓/双仓主库), 回退 macOS 本机 trade-data/trade 镜像。找不到返回 None。
    """
    for c in _db_candidates("etf_national_team.db"):
        if c.exists():
            return c
    return None


def check_signal_accum_nav_lag() -> CheckResult:
    """校验 signal_daily 最新 buy 信号日 vs etf_daily 最新 accum_nav 日滞后（>1 交易日 SEVERE）。

    事故场景(2026-09-04 P0)：02:00 backfill 槽补采写入 9/3 的 OHLC 行但没跑 update_accum_nav，
    accum_nav 全 NULL -> 回测 _batch_load_etf_prices SQL `AND accum_nav IS NOT NULL`(L475-477)
    把 9/3 全部价格行滤掉 -> 9/1-9/4 信号全跳，trades 停 8/31，线上零告警。
    本项 = 把「信号已产生但价格库 accum_nav 没跟上」的断链变成自动可见。
    口径: 滞后 = 最新信号日相对最新 accum_nav 日领先的交易日数（trading_days_between 差值 -1），
    滞后 > 1 交易日 = FAIL(SEVERE)；滞后 1 日(正常盘后时序: 当日信号 vs 昨日 nav) = OK。
    """
    name = "signal_accum_nav_lag"
    sig_db = _find_sentiment_db()
    etf_db = _find_etf_db()
    if sig_db is None or etf_db is None:
        return _warn(name, f"库未找到: signal_db={sig_db} etf_db={etf_db}（无法校验断链，"
                     f"trade-data 主库与 trade 镜像均不存在）")
    try:
        conn = sqlite3.connect(str(sig_db), timeout=5.0)
        row = conn.execute(
            "SELECT MAX(date) FROM signal_daily "
            "WHERE signal IN ('buy','buy_aux','buy_special','buy_backup')"
        ).fetchone()
        conn.close()
        sig_date = row[0] if row else None
        if not sig_date:
            return _ok(name, f"signal_daily 无 buy 系信号，无法校验滞后 (db={sig_db})")
    except Exception as e:
        return _fail(name, f"读 signal_daily 失败: db={sig_db}: {e}")
    try:
        conn = sqlite3.connect(str(etf_db), timeout=5.0)
        row = conn.execute(
            "SELECT MAX(date) FROM etf_daily WHERE accum_nav IS NOT NULL"
        ).fetchone()
        conn.close()
        etf_date = row[0] if row else None
    except Exception as e:
        return _fail(name, f"读 etf_daily 失败: db={etf_db}: {e}")
    if not etf_date:
        return _fail(name, f"etf_daily 无任何 accum_nav 非空行: db={etf_db}（信号断链级）")
    # 滞后交易日数（交易历，防止周末/节假日误判）
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from app.calendar import trading_days_between
        days = len(trading_days_between(etf_date, sig_date)) - 1
        days = max(days, 0)
    except Exception as e:
        return _fail(name, f"交易日历计算失败: {e}")

    if days > 1:
        return _fail(
            name, f"signal_daily 最新信号日 {sig_date} 领先 etf_daily 最新 accum_nav 日 "
            f"{etf_date} {days} 交易日 > 1（回测会滤掉这些信号日，断链级）(sig_db={sig_db}, etf_db={etf_db})")
    if days == 1:
        return _ok(name, f"信号日 {sig_date} 领先 accum_nav 日 {etf_date} 1 交易日（正常盘后时序）")
    return _ok(name, f"信号日 {sig_date} vs accum_nav 日 {etf_date} 滞后 0 交易日")


def check_fapi_mutex() -> CheckResult:
    """FAPI vs mootdx 双源互证校验（#102 转正条件②，2026-09-06）。

    语义：FAPI（同花顺 T+0 dump）与 mootdx 双源对同一交易日的 close 应一致（异源互备，
    监测数据漂移/源损坏）。口径：取两表最新共同交易日，对重叠 (code,date) 逐只比 close，
    差异率 >0.5% 即 FAIL（数据漂移，阻断上线）。

    分级：
      - mootdx 整表空 / fapi 无数据 → WARN（不阻断：观察期源未就绪不算上线阻断）
      - 无共同交易日 → WARN（fapi 缺失当日数据，提示源迟到）
      - 重叠行 close 差异 >0.5% 占比 >0 → FAIL（异源不一致，可能源损坏/字段错位）
      - 否则 OK
    """
    name = "fapi_mutex"
    db = _find_stock_db()
    if db is None:
        return _warn(name, "stock_daily.db 未找到（trade-data 与 trade 均无）")
    try:
        conn = sqlite3.connect(str(db), timeout=10.0)
        # 两表各自最新日期
        m = conn.execute("SELECT MAX(date) FROM mootdx_daily_raw").fetchone()
        f = conn.execute("SELECT MAX(date) FROM fapi_daily_raw").fetchone()
        m_date = m[0] if m else None
        f_date = f[0] if f else None
        if not m_date:
            conn.close()
            return _warn(name, "mootdx_daily_raw 整表空（观察期源未就绪，不阻断）")
        if not f_date:
            conn.close()
            return _warn(name, f"fapi_daily_raw 无数据（mootdx latest={m_date}；fapi 未采集，"
                               f"不阻断——fapi 是新增兜底源）")
        if m_date != f_date:
            conn.close()
            # 日期错位：fapi 落后(mootdx 主链在前)或超前, 提示不阻断(观察期源迟到)
            return _warn(name, f"两源最新日不一致 mootdx={m_date} fapi={f_date}（FAPI 兜底仅对 "
                               f"mootdx 断片日生效，日期错位属观察期正常时序）")
        # 共同最新日逐只比 close：差异率 >0.5% 视为不一致
        rows = conn.execute(
            "SELECT m.code, m.close AS m_close, f.close AS f_close "
            "FROM mootdx_daily_raw m "
            "JOIN fapi_daily_raw f ON f.code = m.code AND f.date = m.date "
            "WHERE m.date = ? AND f.code NOT LIKE '920%'",
            (m_date,),
        ).fetchall()
        conn.close()
    except Exception as e:
        return _fail(name, f"查询 stock_daily.db 失败: {db}: {e}")

    if not rows:
        return _warn(name, f"共同日 {m_date} 无重叠 code（两源宇宙无交集？数据异常）")
    n_overlap = len(rows)
    # close 差异率 > 0.5%（允许 ±0.5% 浮点/舍入差）
    bad = [(r[0], r[1], r[2]) for r in rows
           if r[1] is not None and r[2] is not None and r[1] > 0
           and abs(r[1] - r[2]) / r[1] > 0.005]
    if bad:
        samples = ", ".join(f"{c}:mootdx={mc}/fapi={fc}" for c, mc, fc in bad[:5])
        return _fail(name, f"共同日 {m_date} 重叠 {n_overlap} 只中 {len(bad)} 只 close 差异>0.5%: "
                           f"{samples}（双源数据漂移，阻断上线）")
    return _ok(name, f"共同日 {m_date} 重叠 {n_overlap} 只 close 全部一致（≤0.5%容差）")


def check_accum_nav_map_fresh(data_dir: Path) -> CheckResult:
    """校验 accum_nav_map.json 最新 nav 日期不滞后（净资产曲线 + G/H/I 强平日真价共用数据源）。

    #52 数据供给链机检(2026-09-05): 前端 simnetasset 净资产曲线 + _gihRealizeRealForce 强平日
    真实价均读该文件; 手动一次性生成期曾停在 08-28, 致 9/1-9/4 波动不可见 + __gih_missing_px_
    强平日缺价告警(513400/516390)。deploy.sh 每日重置生成后本项兜底——
    最新 nav 日期滞后 > STALE_DAYS_WARN(3 交易日) = WARN, > STALE_DAYS_FAIL(7 交易日) = FAIL(阻断 deploy)。
    #235 F1(2026-10-09): 口径由自然日改交易日(nav=交易日真价, 长假后首个交易日不应误报);
    日历不可用时回退自然日(见 _lag_trading_days)。check_overview 仍为自然日口径, 勿再写「与之一致」。
    """
    name = "accum_nav_map_fresh"
    path = data_dir / "accum_nav_map.json"
    data, err = _load_json(path)
    if err:
        return _fail(name, err)
    if not isinstance(data, dict) or not data:
        return _fail(name, f"accum_nav_map.json 空或非 dict: {path}")
    last_dt = max(dt for m in data.values() if isinstance(m, dict) for dt in m)
    days = _lag_trading_days(last_dt)
    if days is None:
        return _fail(name, f"accum_nav_map.json 最新 nav 日期格式异常: {last_dt}")
    if days > STALE_DAYS_FAIL:
        return _fail(name, f"accum_nav_map.json 最新 nav 日期={last_dt} 滞后 {days} 交易日 > {STALE_DAYS_FAIL} 交易日(净资产曲线/强平日真价停更)")
    if days > STALE_DAYS_WARN:
        return _warn(name, f"accum_nav_map.json 最新 nav 日期={last_dt} 滞后 {days} 交易日 > {STALE_DAYS_WARN} 交易日")
    return _ok(name, f"最新 nav 日期={last_dt} (滞后 {days} 交易日)")


def check_accum_nav_split_consistency(data_dir: Path) -> CheckResult:
    """per-ETF 拆分 accum_nav/ vs 全量 accum_nav_map.json 同源逐位对账(§5.4⑦ 生成同源机检, 2026-09-17)。

    懒加载上线前提: 前端 per-ETF 懒加载读 accum_nav/{code}.json 的值必须与全量文件 maps[code]
    逐位一致(同一取数口径, 只换「map 如何组装到位」)。本机检 load 全量 + 目录每个 per-ETF 文件,
    逐 code 对 dict 等值, 任何漂移/缺文件/陈旧多文件 = FAIL 阻断(防「全量 vs 拆分」两源漂移)。
    """
    name = "accum_nav_split_consistency"
    full_path = data_dir / "accum_nav_map.json"
    full, err = _load_json(full_path)
    if err:
        return _fail(name, err)
    if not isinstance(full, dict) or not full:
        return _fail(name, f"accum_nav_map.json 空或非 dict: {full_path}")

    split_dir = data_dir / "accum_nav"
    if not split_dir.is_dir():
        return _fail(name, f"accum_nav/ 拆分目录不存在: {split_dir}(懒加载无数据源, 先跑 export_accum_nav_map.py --all)")
    files = sorted(split_dir.glob("*.json"))
    if not files:
        return _fail(name, f"accum_nav/ 无 JSON 文件: {split_dir}(懒加载无数据源)")

    file_codes: set[str] = set()
    bad: list[str] = []
    for f in files:
        code = f.name[:-5]  # 去 ".json"
        if code not in full:
            bad.append(f"{f.name}: 全量文件无此 code(陈旧残留)")
            continue
        file_codes.add(code)
        d, e = _load_json(f)
        if e:
            bad.append(f"{f.name}: {e}")
            continue
        m = full[code]
        if not isinstance(d, dict) or not isinstance(m, dict) or d != m:
            if not isinstance(d, dict) or not isinstance(m, dict):
                bad.append(f"{f.name}: 非 dict 或与全量类型不符")
            else:
                keys_a = set(m.keys()); keys_b = set(d.keys())
                miss = [k for k in keys_a if k not in keys_b]
                extra = [k for k in keys_b if k not in keys_a]
                diff = [k for k in keys_a & keys_b if m[k] != d[k]]
                bad.append(f"{f.name}: 与全量漂移 缺{len(miss)} 多{len(extra)} 值异{len(diff)} 例={diff[:3]}")
    missing_files = [c for c in full if c not in file_codes]
    if missing_files:
        bad.append(f"全量有但拆分缺失 {len(missing_files)} code: {missing_files[:5]}...")
    if bad:
        return _fail(name, "; ".join(bad))
    return _ok(name, f"{len(files)} 个 per-ETF 文件与全量({len(full)} code)逐位一致")


def check_accum_nav_map_price_sane(data_dir: Path) -> CheckResult:
    """校验 accum_nav_map.json 单日价格分布正常(防批量同价污染, P0-2 2026-09-09)。

    # 事故(2026-09-09): 20260908 全 ETF accum_nav 被污染为统一 1.5(1552 只中 1540 只=99%),
    # 净资产曲线末日持仓市值全按 1.5 估值 → 用户看到「较前日 +23393/+22.7%」假涨。
    # 数据链: 主库 etf_daily.accum_nav 当时脏 → export_accum_nav_map.py 原样导出 → R2/static-site 同步上线。
    # 本项机检: 任意日期「非空值 code ≥30 且不同价格数 <5」或「众数价格占比 >80%」即判批量污染,
    # 阻断 deploy(净资产曲线/强平日真价共用该数据源, 污染=展示假涨+强平假盈亏)。
    # 阈值宽松不会误报: 正常单日 1400+ 只 ≈ 1400+ 个不同价格, unique 占比 >95%。
    """
    name = "accum_nav_map_price_sane"
    path = data_dir / "accum_nav_map.json"
    data, err = _load_json(path)
    if err:
        return _fail(name, err)
    if not isinstance(data, dict) or not data:
        return _fail(name, f"accum_nav_map.json 空或非 dict: {path}")
    by_date: dict[str, list[float]] = {}
    for m in data.values():
        if not isinstance(m, dict):
            continue
        for dt, v in m.items():
            try:
                fv = float(v)
            except (TypeError, ValueError):
                continue
            if not (fv > 0):
                continue
            by_date.setdefault(str(dt), []).append(fv)
    bad: list[str] = []
    for dt in sorted(by_date):
        vals = by_date[dt]
        n = len(vals)
        if n < 30:
            continue
        uniq = len(set(round(v, 4) for v in vals))
        if uniq < 5:
            bad.append(f"{dt}: {n} 只仅 {uniq} 个不同价格(批量同价污染)")
            continue
        cnt = collections.Counter(round(v, 4) for v in vals)
        top_v, top_n = cnt.most_common(1)[0]
        if top_n / n > 0.8:
            bad.append(f"{dt}: 众数价格 {top_v} 占 {top_n}/{n}({top_n / n:.0%}, 批量同价污染)")
    if bad:
        samples = "; ".join(bad[:5])
        return _fail(name, f"accum_nav_map 单日价格分布异常: {samples}")
    return _ok(name, f"{len(by_date)} 个日期价格分布正常(无批量同价污染)")


def _latest_published_quarter_end(today: datetime) -> datetime | None:
    """返回最近已发布的季度末（季度末 + 20 天 <= 今天），与 hkex_ccass_quarterly._quarter_end_dates 同口径。

    发布规则：CCASS 季度末后约 20 天才发布（实测 6/30 数据 7/15 发布）。
    """
    y, m = today.year, today.month
    for _ in range(8):
        if m <= 3:
            qe = datetime(y - 1, 12, 31)
        elif m <= 6:
            qe = datetime(y, 3, 31)
        elif m <= 9:
            qe = datetime(y, 6, 30)
        else:
            qe = datetime(y, 9, 30)
        if qe + timedelta(days=20) <= today:
            return qe
        if m <= 3:
            y, m = y - 1, 12
        elif m <= 6:
            y, m = y, 3
        elif m <= 9:
            y, m = y, 6
        else:
            y, m = y, 9
    return None


def check_etf_hist(data_dir: Path) -> CheckResult:
    """校验 etf/ 全史日K产物目录（#10，export_etf_hist.py 生成）。

    事故场景：etf/ 目录丢失或文件为空 -> 前端 ETF 评分弹窗长周期 tab（3m~全部）
    fetchJSON 404 -> 走势区空白。默认 30 日不受影响（读 overview e.ohlc）。
    校验：目录存在 + 文件数>0 + 抽样 date/count/ohlc 结构非空。
    """
    import random

    name = "etf_hist"
    etf_dir = data_dir / "etf"
    if not etf_dir.is_dir():
        return _warn(name, f"etf/ 目录不存在: {etf_dir}（长周期 tab 将空白，"
                     f"跑 export_etf_hist.py 生成；默认30日不受影响）")

    files = sorted(etf_dir.glob("*.json"))
    if not files:
        return _warn(name, f"etf/ 目录无 JSON 文件: {etf_dir}")

    # 抽样最多 5 只验结构（date 非空 / count>0 / ohlc 数组非空）
    sample = random.sample(files, min(5, len(files)))
    bad = []
    for f in sample:
        d, err = _load_json(f)
        if err:
            bad.append(f"{f.name}: {err}")
            continue
        if not d.get("date") or not d.get("count") or not d.get("ohlc"):
            bad.append(f"{f.name}: date/count/ohlc 有空值")
        elif len(d["ohlc"]) != d["count"]:
            bad.append(f"{f.name}: count={d['count']} != len(ohlc)={len(d['ohlc'])}")
    if bad:
        return _fail(name, "; ".join(bad))
    return _ok(name, f"{len(files)} 只 ETF 全史日K，抽样 {len(sample)} 只结构正常")


def _find_public_fund_db() -> Path | None:
    """定位公募基金库 public_fund.db（fund_daily_nav 写入端同库）。

    env REPO/GIT_REPO 优先(单仓/双仓主库), 回退 macOS 本机 trade-data/trade 镜像。找不到返回 None。
    """
    for p in _db_candidates("public_fund.db"):
        if p.exists():
            return p
    return None


def _sample_fund_nav_mismatches(nav_dir: Path, db: Path, sample_n: int, *, targets=None, failed_items=None) -> list[tuple[str, list, list]]:
    """nav_bucket 抽样 vs DB 逐位比对（**同源单实现**，check_fund_nav 第4层 + --fundnav-stale-probe 共用）。

    每桶随机取 1 只，DB 取该 code 最新 3 个 unit_nav 非空点（日期降序），产物取尾部 3 点（降序），
    逐位比对 [date, unit_nav, acc_nav]。返回 [(code, got, exp)]（不一致项；空 = 全一致）。

    抽到实现单点化的原因（§5.4⑦ 防「第二份实现」漂移）：deploy 自愈（C1，2026-10-13）需要问
    「是否 DB 领先产物」，若另写一份比对，前端/校验/自愈三处口径迟早漂移。比对口径只此一处。
    """
    import random

    files = sorted(nav_dir.glob("*.json"))
    if not files and targets is None:
        return []
    sample = ([(nav_dir / t["bucket"], t["code"]) for t in targets] if targets is not None else [])
    sample += [(f, None) for f in random.sample(files, min(sample_n, len(files)))]
    mismatches: list[tuple[str, list, list]] = []
    conn = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)
    try:
        for f, fixed_code in sample:
            d, err = _load_json(f)
            if err or not isinstance(d, dict) or not d:
                if fixed_code is not None:
                    raise ValueError(f"定点桶不可读: {f.name}: {err}")
                continue
            code = fixed_code if fixed_code is not None else random.choice(sorted(d.keys()))
            if code not in d:
                raise ValueError(f"定点基金缺失: {f.name}/{code}")
            payload = d[code]
            if not isinstance(payload, dict):
                raise ValueError(f"payload 非对象: {f.name}/{code}")
            nav = payload.get("nav")
            if not isinstance(nav, list) or any(not isinstance(r, list) or len(r) != 3 for r in nav):
                raise ValueError(f"nav 形状错误: {f.name}/{code}")
            if fixed_code is not None:
                if payload.get("code") != code or type(payload.get("count")) is not int or payload["count"] != len(nav):
                    raise ValueError(f"定点 payload 元数据异常: {f.name}/{code}")
                if payload.get("date") != (nav[-1][0] if nav else ""):
                    raise ValueError(f"定点 payload 日期异常: {f.name}/{code}")
                for date, unit, acc in nav:
                    if (not isinstance(date, str) or re.fullmatch(r"[0-9]{8}", date) is None
                            or type(unit) not in (int, float) or not math.isfinite(unit)
                            or (acc is not None and (type(acc) not in (int, float) or not math.isfinite(acc)))):
                        raise ValueError(f"定点 nav 字段异常: {f.name}/{code}")
                    datetime.strptime(date, "%Y%m%d")
            rows = conn.execute(
                "SELECT date, unit_nav, acc_nav FROM fund_daily_nav "
                "WHERE fund_code=? AND unit_nav IS NOT NULL ORDER BY date DESC LIMIT 3",
                (code,),
            ).fetchall()
            got = [(r[0], r[1], r[2]) for r in rows]
            exp = [(r[0], r[1], r[2]) for r in list(reversed(payload.get("nav", [])))[:3]]
            if got != exp:
                mismatches.append((code, got, exp))
                if failed_items is not None:
                    failed_items.append({"bucket": f.name, "code": code,
                                         "direction": _fundnav_direction(got, exp)})
    finally:
        conn.close()
    return mismatches


# ── fund_nav 第三口径阈值（C2，2026-10-13；治「DB 自身破损 ⇒ 同源比对假绿」）──────────────
# 病灶：原 check_fund_nav 的 DB↔产物比对是**同源比对** —— DB 某交易日整列 unit_nav 全 NULL 时，
# 产物按同一破损 DB 重出 ⇒ 两侧同值 ⇒ 判 PASS（假绿）。10-08/09/12 三日全 NULL 那晚即如此：
# 产物最新日停在 09-30，校验却 PASS（check_data_gap[severe] 当晚抓到了 DB 破损，但校验没联动）。
FUND_NAV_DBDAY_WINDOW_DAYS = 30   # 只扫最近 30 自然日（≈最近 20 交易日，长假也够；PK(date,fund_code)
                                  # 使 WHERE date>=? 走范围扫描，实测云上量级 ~1s，不拖 deploy）
FUND_NAV_DBDAY_MIN_ROWS = 1000    # 「显著交易日」行数下限：整日写入 ~24000 行，阈值取 1000 留两个数量级
                                  # 余量 —— 只写了几只新基金的零星行（本来就无数据的新基金）不参与判定，
                                  # 保住真故障判别维度（不把「新基金无数据」误判成缺口）
FUND_NAV_DBDAY_RECENT_N = 3       # 参与判定的最近 N 个显著交易日


def _fund_nav_db_day_coverage(db: Path) -> tuple[str | None, str | None]:
    """源 DB 逐日 unit_nav 非空覆盖率（第三口径）。返回 (fail_msg, warn_msg)，都 None = 正常。

    判定（阈值/依据见上方常量注释）：
      · 最新显著交易日 unit_nav 非空数 == 0 → FAIL（正是「假绿」时点：DB 最新有效日回退到更早，
        产物按同源重出也停在更早 ⇒ 同源比对永远 PASS；且重出无法自愈，必须阻断+人工修源）；
      · 最近 N 个显著交易日均全 NULL → FAIL（总停摆，上一条已覆盖，文案补明）；
      · 更早的（非最新）显著交易日全 NULL → WARN 不阻断（历史空洞由 check_data_gap[severe] 管；
        若并入 FAIL，遇不可恢复的历史空洞会永久阻断全站 deploy —— 与「不再频繁触发」相悖）。

    只查 unit_nav **不查 acc_nav**：10-08 acc_nav 全 NULL 属「无来源可补」的已知残留，
    纳入判定等于永久阻断 deploy（诚实标注：acc 维度仍是盲区，登记见实施报告遗留项）。
    """
    window_start = (datetime.now() - timedelta(days=FUND_NAV_DBDAY_WINDOW_DAYS)).strftime("%Y%m%d")
    try:
        conn = sqlite3.connect(str(db), timeout=5.0)
        try:
            rows = conn.execute(
                "SELECT date, COUNT(*) AS n, "
                "SUM(CASE WHEN unit_nav IS NOT NULL THEN 1 ELSE 0 END) AS nn "
                "FROM fund_daily_nav WHERE date >= ? AND date != '' "
                "GROUP BY date HAVING COUNT(*) >= ? ORDER BY date DESC LIMIT ?",
                (window_start, FUND_NAV_DBDAY_MIN_ROWS, FUND_NAV_DBDAY_RECENT_N),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as e:
        return (None, f"第三口径读库失败(db={db}): {e}（DB 破损判定跳过，请人工核对）")

    if not rows:
        return (None, None)  # 窗口内无显著交易日（长假/空库），不判
    latest_date, latest_n, latest_nn = rows[0]
    if latest_nn == 0:
        all_bad = all(r[2] == 0 for r in rows)
        detail = (f"（最近 {len(rows)} 个显著交易日均全 NULL，采集总停摆）" if all_bad else "")
        return (
            f"最近显著交易日 {latest_date} unit_nav 全为 NULL({latest_n} 行/非空 0){detail}"
            f" —— 源 DB 整日破损(采集/上游未发布整列), 产物同源重出无法自愈; 第三口径治假绿(2026-10-13)",
            None,
        )
    broken = [(d, n) for (d, n, nn) in rows[1:] if nn == 0]
    if broken:
        return (
            None,
            f"近邻显著交易日 {'/'.join(d for d, _ in broken)} unit_nav 全为 NULL(非最新日, 记 WARN 不阻断; "
            f"历史空洞由 check_data_gap[severe] 管)",
        )
    return (None, None)


def _fundnav_direction(got, exp):
    """Only strictly dated DB-ahead pairs authorize rebuilding; same-date edits are unknown."""
    try:
        if any(re.fullmatch(r"[0-9]{8}", str(rows[0][0])) is None for rows in (got, exp) if rows):
            return "unknown"
        gd = datetime.strptime(str(got[0][0]), "%Y%m%d") if got else None
        ed = datetime.strptime(str(exp[0][0]), "%Y%m%d") if exp else None
    except (ValueError, TypeError, IndexError):
        return "unknown"
    if gd is not None and (ed is None or gd > ed):
        return "db_ahead"
    if ed is not None and (gd is None or gd < ed):
        return "db_behind"
    return "unknown"


def _fundnav_context(data_dir, db):
    # Capture the DB actually chosen by check_fund_nav; do not infer it from data_dir.
    return {"data_dir": str(data_dir.resolve()),
            "db": str(db.resolve()) if db is not None else None}


def _load_fundnav_failed_summary(path, data_dir):
    with open(path, encoding="utf-8") as f:
        payload = json.load(f)
    if not isinstance(payload, dict) or not isinstance(payload.get("fundnav_failed_items"), list):
        raise ValueError("summary 缺结构化 fundnav_failed_items")
    context = payload.get("fundnav_context")
    if (not isinstance(context, dict)
            or not isinstance(context.get("data_dir"), str)
            or not isinstance(context.get("db"), str) or not context["db"]):
        raise ValueError("summary 缺明确的 data_dir/DB 路径上下文，不推断身份")
    if context["data_dir"] != str(data_dir.resolve()):
        raise ValueError("summary data_dir 与本次 --data-dir 不匹配")
    db = _find_public_fund_db()
    if db is None or context["db"] != str(db.resolve()):
        raise ValueError("summary DB 与本次实际选用的 DB 不匹配")
    items = payload["fundnav_failed_items"]
    if len(items) > 256:
        raise ValueError("失败对象超过桶数上限")
    seen = set()
    for t in items:
        if (not isinstance(t, dict) or not isinstance(t.get("bucket"), str)
                or re.fullmatch(r"[0-9a-f]{2}\.json", t["bucket"]) is None
                or not isinstance(t.get("code"), str) or not t["code"]
                or len(t["code"]) > 256
                or t.get("direction") not in {"db_ahead", "db_behind", "unknown"}):
            raise ValueError("失败对象格式非法")
        key = (t["bucket"], t["code"])
        if key in seen:
            raise ValueError("失败对象重复")
        seen.add(key)
    return items


def _check_fundnav_known(data_dir, targets):
    if not targets:
        return _ok("fund_nav_known", "无首轮失败对象")
    db = _find_public_fund_db()
    if db is None:
        return _fail("fund_nav_known", "定点复验找不到 DB")
    try:
        pairs = _sample_fund_nav_mismatches(data_dir / "nav_bucket", db, 0, targets=targets)
    except (OSError, ValueError, TypeError, IndexError, sqlite3.Error) as e:
        return _fail("fund_nav_known", f"定点复验异常: {e}")
    if pairs:
        return _fail("fund_nav_known", f"首轮失败对象仍不一致: {[p[0] for p in pairs]}")
    return _ok("fund_nav_known", f"首轮 {len(targets)} 个失败对象逐位一致")


def probe_fund_nav_db_ahead(data_dir: Path, targets=None) -> tuple[int, str]:
    """探测 nav_bucket 是否「DB 领先产物」（deploy 自愈 C1 用，2026-10-13）。返回 (exit_code, 原因)。

    背景（根因见 docs/ops/stale-navbucket-rootcause-20261013.md）：nav_bucket 产物一天只在
    17:50 update_all 重出一次，其余链（16:30/17:00/21:00/02:00/05:00…）只过闸不重出 ⇒ 一旦 DB
    被改新（当日采集写库 / 手工修复）而产物未重出，到次日 17:50 之间**每个** deploy 的 fund_nav
    校验必 FAIL ⇒ 全站部署被终止 + severe 告警（10-12 22:41 → 10-13 17:50 长达约 19h。）

    退出码：3 = 检测到 DB 领先产物（可自愈：产物是用「更全的 DB」重建，数据只增不减）；
            0 = 未检测到 / 无法判定（产物缺失、DB 找不到、抽样查询失败）。

    **只认「DB 领先」方向，绝不认「DB 落后」**：反方向（产物比 DB 新，例如 DB 被损坏/回退）重出
    等于「用坏数据覆盖好数据」，会把真故障洗成 PASS —— 那是掩盖而非自愈，必须照旧 FAIL 阻断。
    比对口径与 check_fund_nav 第4层完全同源（共用 _sample_fund_nav_mismatches）。
    """
    nav_dir = data_dir / "nav_bucket"
    if not nav_dir.is_dir() or not any(nav_dir.glob("*.json")):
        return 0, "nav_bucket 产物缺失, 不判 DB 领先(交校验本体处理)"
    db = _find_public_fund_db()
    if db is None:
        return 0, "未找到 public_fund.db, 无法判定"
    try:
        sample_n = max(5, int(os.environ.get("FUND_NAV_SAMPLE_N", "30")))
    except ValueError:
        sample_n = 30
    try:
        if targets is not None and any(t["direction"] != "db_ahead" for t in targets):
            return 0, "首轮含反向/未知方向，不重出"
        pairs = _sample_fund_nav_mismatches(nav_dir, db, sample_n, targets=targets)
    except (OSError, ValueError, TypeError, IndexError, sqlite3.Error) as e:
        return 0, f"抽样查询失败(db={db}): {e}"
    if any(_fundnav_direction(got, exp) != "db_ahead" for _, got, exp in pairs):
        return 0, "含反向/未知方向，不重出"
    ahead = [(code, str(got[0][0]), str(exp[0][0]) if exp else "")
             for code, got, exp in pairs]

    if ahead:
        c, gd, ed = ahead[0]
        return 3, (f"命中 DB 领先产物: {len(ahead)}/{len(pairs)} 抽样不一致且方向为 DB 领先"
                   f"(如 {c}: DB={gd} vs 产物={ed or '空'}), 可自愈重出")
    return 0, f"未命中 DB 领先产物(抽样 {len(pairs)} 只, 不一致 {len(pairs)} 只且方向非 DB 领先)"


def check_fund_nav(data_dir: Path) -> CheckResult:
    """校验 nav_bucket/ 桶化全史净值产物目录（#11，export_fund_nav.py 生成）。

    2026-09-23 桶化(docs/ops/task-slow-rootcause-20260923.md §9B): 产物从
    fund_nav/{code}.json 26458 文件 -> nav_bucket/{xx}.json 256 桶(每桶 {code: payload}
    map, 桶名=hash(code) 末 8bit)。校验四层对齐桶结构（codex-001 medium 加深）：
      1) 目录存在 + 桶数>0 + 桶内 code 数>0;
      2) **全量轻量结构校验**: 逐桶 json.load + 顶层 dict + 桶内每 payload code/date 存在
         （桶 256 个 json.load ~527MB 实测 ~8s; 防随机抽样漏掉大面积定向损坏穿透）,
         抽样数可用 env FUND_NAV_SAMPLE_N 调节(默认 30);
      3) 覆盖率: 桶内 code 并集 vs DB distinct fund_code
         （常规 <90% FAIL / <95% WARN; deploy 模式收紧到 <98% FAIL——deploy 是最后闸门）;
      4) 抽样最多 N 只 DB<->产物逐位一致（最新 3 个有效净值点 date/unit_nav/acc_nav 全等；
         空数据基金两侧均为空序列, 天然一致）；
      5) **第三口径（2026-10-13 治假绿）**：源 DB 逐日 unit_nav 非空覆盖率 —— 第 4 层是**同源比对**，
         DB 自身整日全 NULL 时两侧同值 ⇒ 假绿（10-08/09/12 三日全 NULL 那晚即如此）；本层直接看
         DB 的「最新显著交易日」是否整列无值（判据/阈值见 _fund_nav_db_day_coverage）。
    """
    import random

    name = "fund_nav"
    nav_dir = data_dir / "nav_bucket"
    if not nav_dir.is_dir():
        return _warn(name, f"nav_bucket/ 目录不存在: {nav_dir}（基金弹窗「净值走势」将空白，"
                     f"跑 export_fund_nav.py 生成；评分/凯利区块不受影响）")

    files = sorted(nav_dir.glob("*.json"))
    if not files:
        return _warn(name, f"nav_bucket/ 目录无 JSON 文件: {nav_dir}")
    if len(files) > 256:
        return _fail(name, f"nav_bucket/ 桶文件数 {len(files)} > 256（桶数应固定 256, "
                           f"疑似 hash 分桶实现漂移/残留旧文件）")

    # codex-001 medium: 抽样数可配置(env FUND_NAV_SAMPLE_N, 默认 5->30), deploy 模式下
    # 大面积损坏靠全量轻量层兜住, 抽样只负责深度形状/DB 逐位比对
    try:
        sample_n = max(5, int(os.environ.get("FUND_NAV_SAMPLE_N", "30")))
    except ValueError:
        sample_n = 30

    # ── 第2层: 全量轻量结构校验(逐桶 json.load, 校验顶层 dict + 桶内每 payload 形状)──
    light_bad = []
    bucket_codes: dict[str, list] = {}   # 桶名 -> 桶内 code 列表(覆盖率用)
    total_codes = 0
    for f in files:
        try:
            with open(f, "r", encoding="utf-8") as fh:
                d = json.load(fh)
            if not isinstance(d, dict):
                light_bad.append(f"{f.name}: 顶层非对象({type(d).__name__})")
                continue
            b_codes = []
            for c, payload in d.items():
                if not isinstance(payload, dict):
                    light_bad.append(f"{f.name}: code {c} 的 payload 非对象")
                    break
                if payload.get("code") != c:
                    light_bad.append(f"{f.name}: code {c} 的 payload.code 不一致({payload.get('code')!r})")
                    break
                # date 口径对齐抽样层空数据契约: 键必须存在, 值允许空串
                # （count==0 合法空数据基金 exporter 写 date="", 实测 136/26118 只）
                if "date" not in payload:
                    light_bad.append(f"{f.name}: code {c} 缺 date")
                    break
                if not isinstance(payload.get("nav"), list):
                    light_bad.append(f"{f.name}: code {c} nav 非数组")
                    break
                b_codes.append(c)
            else:
                bucket_codes[f.name] = b_codes
                total_codes += len(b_codes)
        except json.JSONDecodeError as e:
            light_bad.append(f"{f.name}: JSON 解析失败 {e}")
        except OSError as e:
            light_bad.append(f"{f.name}: 读取失败 {e}")
        if len(light_bad) >= 8:
            break
    if light_bad:
        return _fail(name, f"全量轻量结构校验 {len(light_bad)}+ 个坏桶/坏 payload 如: "
                     + "; ".join(light_bad[:4]))
    if total_codes == 0:
        return _fail(name, "nav_bucket/ 桶内 code 总数为 0（产物为空）")

    # 桶内所有 code 列表(桶间互斥: 每基金只在一个桶, 并集=sum, 无重复)
    all_codes = [c for cs in bucket_codes.values() for c in cs]

    # 结构抽验(最多 N 只): 随机取 N 个桶各 1 只, date/count/nav 非空且 count==len(nav);
    # count==0 合法空数据放行
    sample = random.sample(files, min(sample_n, len(files)))
    bad = []
    empty_cnt = 0
    checked = 0
    for f in sample:
        try:
            d, err = _load_json(f)
            if err:
                bad.append(f"{f.name}: {err}")
                continue
            if not isinstance(d, dict) or not d:
                bad.append(f"{f.name}: 桶顶层非对象/空桶({type(d).__name__})")
                continue
            code = random.choice(sorted(d.keys()))
            payload = d[code]
            if not isinstance(payload, dict):
                bad.append(f"{f.name}: code {code} payload 非对象")
                continue
            count = payload.get("count")
            # 空数据契约: count 必须严格 int==0 且非 bool; nav 空数组; 含 code/name/source + date 字段
            if count == 0:
                if not isinstance(count, int) or isinstance(count, bool):
                    bad.append(f"{f.name}[{code}]: count==0 但类型非 int({type(count).__name__})")
                elif not isinstance(payload.get("nav"), list) or len(payload["nav"]) != 0:
                    bad.append(f"{f.name}[{code}]: 空数据但 nav 非空/非数组")
                else:
                    missing = [k for k in ("code", "name", "source")
                               if k not in payload or payload.get(k) in (None, "")]
                    if missing:
                        bad.append(f"{f.name}[{code}]: 空数据缺关键字段 {missing}")
                    elif "date" not in payload:
                        bad.append(f"{f.name}[{code}]: 空数据缺 date 字段")
                    else:
                        empty_cnt += 1
                        checked += 1
                continue
            # 非空数据: 关键字段存在 + count 为 int + count==len(nav) + 逐项校验 nav 形状
            if count is None or not payload.get("date") or not payload.get("nav"):
                bad.append(f"{f.name}[{code}]: date/count/nav 有空值")
                continue
            if not isinstance(count, int) or isinstance(count, bool):
                bad.append(f"{f.name}[{code}]: count 类型非 int({type(count).__name__})")
                continue
            if len(payload["nav"]) != count:
                bad.append(f"{f.name}[{code}]: count={count} != len(nav)={len(payload['nav'])}")
                continue
            for row in payload["nav"]:
                if not isinstance(row, (list, tuple)) or len(row) != 3:
                    bad.append(f"{f.name}[{code}]: nav 元素非 [date,unit_nav,acc_nav] 三元组")
                    break
                rdate, unit, acc = row
                if not isinstance(rdate, str) or not rdate:
                    bad.append(f"{f.name}[{code}]: nav 元素 date 非法")
                    break
                if not isinstance(unit, (int, float)) or (acc is not None and not isinstance(acc, (int, float))):
                    bad.append(f"{f.name}[{code}]: nav 元素 unit_nav/acc_nav 非数值")
                    break
            checked += 1
        except Exception as e:
            bad.append(f"{f.name}: 抽样校验异常 {type(e).__name__}: {e}")
    if bad:
        return _fail(name, "; ".join(bad[:4]))

    # 覆盖率: 桶内 code 并集 vs DB distinct fund_code
    db = _find_public_fund_db()
    db_codes = None
    _dbday_warn = None   # 第三口径(below)的 WARN 文案; 提前初始化防 db 缺失分支 NameError
    conn = None
    if db:
        try:
            conn = sqlite3.connect(str(db), timeout=5.0)
            db_codes = {r[0] for r in conn.execute(
                "SELECT DISTINCT fund_code FROM fund_daily_nav "
                "WHERE fund_code IS NOT NULL AND fund_code != ''")}
        except sqlite3.Error as e:
            return _fail(name, f"读 public_fund.db 失败(db={db}): {e}")
        finally:
            if conn is not None:
                conn.close()
    if db_codes:
        # codex-001 low: exporter 会把非法字符替换成 _（_safe_code, 同 export_fund_nav.py）,
        # DB 脏 code 场景下桶内 code(原始值) 与 DB code 直接交集可能错位 -> safe 映射再算
        safe_re = re.compile(r"[^A-Za-z0-9_]")

        def _safe_code(code: str) -> str:
            return safe_re.sub("_", str(code or "").strip())

        fname_to_codes: dict[str, list[str]] = {}
        for c in db_codes:
            fname_to_codes.setdefault(_safe_code(c), []).append(c)
        collisions = [k for k, v in fname_to_codes.items() if len(v) > 1]
        local_codes = {_safe_code(c) for c in all_codes}
        covered = len(local_codes & set(fname_to_codes))
        ratio = covered / len(db_codes)
        if collisions:
            print(f"  ⚠ {name}: safe_code 映射碰撞 {len(collisions)} 个"
                  f"如: {collisions[:3]}（DB 脏 code, 覆盖率口径含近似误差）")
        # codex-001 medium: deploy 模式收紧到 <98% FAIL（deploy 是上线最后闸门,
        # 大面积导出半途/定向删除在常规阈值下只 WARN 不阻断, deploy 链应更严）
        if _deploy_mode:
            if ratio < 0.98:
                return _fail(name, f"覆盖率 {ratio:.1%} ({covered}/{len(db_codes)}) < 98%"
                             f"（deploy 闸门收紧档），疑似导出半途/数据源变更")
        elif ratio < 0.90:
            return _fail(name, f"覆盖率 {ratio:.1%} ({covered}/{len(db_codes)}) < 90%，"
                         f"疑似导出半途/数据源变更")
        warn_line = (f"；覆盖率 {ratio:.1%}" if ratio < 0.95 else "")
        if ratio < 0.95:
            bad = [f"覆盖率 {ratio:.1%} ({covered}/{len(db_codes)}) < 95%"]
            return _warn(name, bad[0])

        # DB<->产物逐位一致抽验: 每只取 DB 最新 3 个有效净值点与产物尾部全等比对
        # ── 第三口径(2026-10-13 治假绿): 先判源 DB 自身是否整日破损 ──
        # 必须在同源比对**之前**: DB 整日全 NULL 时同源比对必然 PASS(假绿), 若不先判会把
        # 「DB 破损」报成 OK。D 层用的是 db 句柄(见上方覆盖率块已确认 db 存在)。
        _dbday_fail, _dbday_warn = _fund_nav_db_day_coverage(db)
        if _dbday_fail:
            return _fail(name, _dbday_fail)

        failed_items = []
        try:
            pairs = _sample_fund_nav_mismatches(nav_dir, db, sample_n, failed_items=failed_items)
        except (OSError, ValueError, TypeError, IndexError, sqlite3.Error) as e:
            return _fail(name, f"读 public_fund.db 失败(db={db}): {e}")

        def _dir_note(g0, e0) -> str:
            """方向注记(2026-08-27 文案修): got/exp 均按日期降序, [0]=最新一条。

            旧文案打 got[-1]/exp[-1](尾3 中最旧一条), 观感像"DB 缺一天", 而真实多数
            场景是"DB 多了新净值、产物待重出"(fund_nav 时序倒挂; 根治见 update_all.sh
            先 export 再过闸)。此处取两侧最新一条 + 按最新日期差自动标注方向与天数,
            并打印完整尾3 序列便于逐位核对。日期格式=DB/产物一致的 YYYYMMDD text。
            """
            try:
                g = datetime.strptime(str(g0), "%Y%m%d").date()
                e = datetime.strptime(str(e0), "%Y%m%d").date()
            except (ValueError, TypeError):
                return "方向未知: 最新日期无法解析(人工核对)"
            gap = (g - e).days
            if gap > 0:
                return f"DB 领先产物 {gap} 天(新净值已入库, 产物待重出)"
            if gap < 0:
                return f"DB 落后产物 {abs(gap)} 天(数据缺失)"
            return "最新日期相同但数值不一致(疑似净值修正)"

        if pairs:
            mismatch = [
                f"{code}: [{_dir_note(got[0][0] if got else None, exp[0][0] if exp else None)}] "
                f"DB最新={got[0] if got else '[]'} vs 产物最新={exp[0] if exp else '[]'}; "
                f"DB尾3={got} vs 产物尾3={exp}"
                for code, got, exp in pairs
            ]
            result = _fail(name, "DB↔产物不一致: " + "; ".join(mismatch[:3]))
            result.fundnav_failed_items = failed_items
            result.fundnav_context = _fundnav_context(data_dir, db)
            return result

    msg = f"{len(files)} 桶/{total_codes} 只基金全史净值，抽样 {checked} 只结构+DB逐位一致"
    if empty_cnt:
        msg += f"（含合法空数据基金 {empty_cnt} 只）"
    if db_codes and len({_safe_code(c) for c in all_codes} & set(fname_to_codes)) / len(db_codes) >= 0.95:
        msg += "，覆盖率 ≥95%"
    result = _warn(name, _dbday_warn) if _dbday_warn else _ok(name, msg)
    result.fundnav_context = _fundnav_context(data_dir, db)
    return result


def check_a_fund_north_quarterly() -> CheckResult:
    """校验主库 daily_metric 的 a_fund_north_quarterly 最新季度行存在。

    事故场景：季度闸门/采集异常（CCASS 爬取失败/写穿缓存被杀）致指标缺失或冻结时静默——
    前端北向季度指标卡显示旧值/空。期望最新行 date = 最近已发布季度末（季度末+20 天 < 今天），
    缺失或滞后 = FAIL（闸门每天 16:35/21:00 跳过、02:00 强制重算，正常应始终有当季行）。

    2026-08-24 codex 外审误报教训（rev-20260824-001）：外部 reviewer 沙箱环境审计时段撞上
    采集进程写库，connect 后查询报错走 except -> FAIL，而其手工 sqlite3 另一时刻能查到数据；
    因 FAIL msg 不带库路径与异常语境，reviewer 无法对齐环境，臆断为「查询列名与 schema 不匹配」
    （实证：metric_id 列名全历史正确，git log -S 'metric_name' 全历史 0 命中）。防再犯：
    本项所有 FAIL/WARN/OK msg 一律带 db 路径，锁竞争类异常显式标注语境——机检失败必须
    环境可对齐、根因可自解释，禁止让 reviewer 猜（§23.11 绝不静默精神）。
    """
    name = "a_fund_north_quarterly"
    db = _find_sentiment_db()
    if db is None:
        return _warn(name, "sentiment.db 未找到（trade-data 主库与 trade 镜像均不存在），"
                     "无法校验 a_fund_north_quarterly")
    try:
        conn = sqlite3.connect(str(db), timeout=5.0)
        row = conn.execute(
            "SELECT date, value FROM daily_metric "
            "WHERE metric_id='a_fund_north_quarterly' AND value IS NOT NULL "
            "ORDER BY date DESC LIMIT 1"
        ).fetchone()
        conn.close()
    except Exception as e:
        # 锁竞争专项提示：审计/机检若在采集时点（16:35/17:50/21:00 前后）撞写锁会到这，
        # 属环境时点问题非数据缺失，msg 必须说清，防被误读为 schema/权限问题。
        hint = "（库被占用，疑似采集进程持写锁，请避开采集时点重跑复验；非数据缺失/schema 问题）" \
            if "locked" in str(e).lower() else ""
        return _fail(name, f"读 sentiment.db 失败{hint}: db={db}: {e}")

    expected = _latest_published_quarter_end(datetime.now())
    if expected is None:
        return _warn(name, f"无法确定最近已发布季度末 (db={db})")
    expected_str = expected.strftime("%Y%m%d")

    if not row:
        return _fail(name, f"daily_metric 无 a_fund_north_quarterly 非空行"
                     f"（季度采集异常/闸门冻结，应至少存在最近已发布季度末 {expected_str}；db={db}）")
    rdate, rval = row
    if rdate == expected_str:
        return _ok(name, f"最新季度行存在 date={rdate} value={rval:.2f} 亿 (db={db})")
    return _fail(name, f"最新季度行 date={rdate} != 期望 {expected_str}"
                 f"（季度闸门/采集异常致指标滞后，应 02:00 强制重算补回；db={db}）")


def check_fund_index_daily() -> CheckResult:
    """校验 fund_index_daily 最新日期不滞后（#257 D1，2026-10-17）。

    病灶（2026-10-14 夜间告警分流发现，静默降级）：fund_index_daily 最新停在 20260929
    却**零告警覆盖**（scripts/ 下无该表任何 checker、check_data_integrity 无该表字样）。
    消费方 = position_estimate 反推算法 + IR/Alpha 回归（app/queries.py:2802、
    static-site/export.py:700 均读该表） ⇒ 公募 tab 预估仓位/报告期静默停在 09-29，
    属「数据停了但台账零条告警」的检查侧盲区（#154/#241 同族：数据供给链缺「机检」件）。

    采集节奏（**阈值依据，先考证非拍脑袋**）：
      · 写点 = app/collector/public_fund.py:fetch_index_daily（baostock 拉 hs300/csi500/gem
        三指数日频 INSERT OR REPLACE），由 scripts/public_fund_daily.sh 每交易日
        16:20（主槽）+ 17:00（兜槽）触发 pipeline_daily → fetch_index_daily(end_date=今日)。
      · 期望滞后 = 0（当日盘后采到 T）或 1（16:20 采时源未发全、17:00 兜槽补；或盘中读昨值）。
      · 交易日口径（_lag_trading_days，与 check_accum_nav_map_fresh 同源）：长假后首个
        交易日不误报（自然日口径会把国庆后首个交易日误判成 8 天滞后）。
    阈值（**复用仓库既有 daily-freshness 常量，与 6 个同类 check 同源、非新造**）：
      · 滞后 > STALE_DAYS_WARN(3) 交易日 = WARN（日频数据可能停更，deploy 输出可见）；
      · 滞后 > STALE_DAYS_FAIL(7) 交易日 = FAIL（停更故障：deploy 阻断 + severe 告警）。
    环境缺库 = WARN（与 check_a_fund_north_quarterly / check_fapi_mutex 同款：库找不到
    不误判为数据故障）；库锁竞争 = FAIL 但 msg 显式标注语境（同 a_fund_north_quarterly 先例）。
    """
    name = "fund_index_daily"
    db = _find_public_fund_db()
    if db is None:
        return _warn(name, "public_fund.db 未找到（trade-data 主库与 trade 镜像均不存在），"
                     "无法校验 fund_index_daily")
    try:
        conn = sqlite3.connect(str(db), timeout=5.0)
        row = conn.execute("SELECT MAX(date) FROM fund_index_daily").fetchone()
        conn.close()
    except Exception as e:  # noqa: BLE001
        hint = "（库被占用，疑似采集进程持写锁，请避开采集时点重跑复验；非数据缺失/schema 问题）" \
            if "locked" in str(e).lower() else ""
        return _fail(name, f"读 public_fund.db 失败{hint}: db={db}: {e}")

    latest = row[0] if row else None
    if not latest:
        return _fail(name, f"fund_index_daily 无任何行（反推算法基准指数缺失，"
                     f"公募 tab 预估仓位算不出；db={db}）")
    days = _lag_trading_days(latest)
    if days is None:
        return _fail(name, f"fund_index_daily 最新日期格式异常: {latest!r} (db={db})")
    if days > STALE_DAYS_FAIL:
        return _fail(name, f"fund_index_daily 最新 date={latest} 滞后 {days} 交易日 > "
                     f"{STALE_DAYS_FAIL} 交易日（position_estimate 反推/IR-Alpha 基准停更，"
                     f"公募 tab 预估仓位陈旧；db={db}）")
    if days > STALE_DAYS_WARN:
        return _warn(name, f"fund_index_daily 最新 date={latest} 滞后 {days} 交易日 > "
                     f"{STALE_DAYS_WARN} 交易日 (db={db})")
    return _ok(name, f"最新 date={latest} (滞后 {days} 交易日)")


def _load_track_map(repo_data_dir: Path) -> tuple[dict | None, str | None]:
    """读 board_etf_map.json -> {index_id: {code: entry}}（_meta/非 list 值跳过）。

    读不到/结构坏返回 (None, err)；调用方转 FAIL。"""
    bmap, err = _load_json(repo_data_dir / "board_etf_map.json")
    if err:
        return None, err
    if not isinstance(bmap, dict):
        return None, f"board_etf_map.json 不是 dict: {type(bmap).__name__}"
    out: dict[str, dict] = {}
    for idx, v in bmap.items():
        if idx.startswith("_") or not isinstance(v, list):
            continue
        out[idx] = {e.get("code"): e for e in v if isinstance(e, dict) and e.get("code")}
    return out, None


def _ts_float(v) -> float | None:
    """track_score 值 -> float；None/解析失败返回 None（灰灭/脏值，与对侧 None 同判）。"""
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _ts_equal(a: float | None, b: float | None) -> bool:
    """快照全等判定：双方同 None（一致灰灭）= 等；单侧 None = 不等；数值比 ±_TS_EQ_TOL。"""
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return abs(a - b) <= _TS_EQ_TOL


def check_track_score_map_vs_index(data_dir: Path, repo_data_dir: Path) -> CheckResult:
    """校验① board_etf_map vs index/{id}-all.json 全量 pair track_score 全等（#29）。

    index 详情 etfs 是 map 的快照（queries.etf_for 读同一文件透传），快照应全等。
    不等 = 增量门控漏依赖回归（#29 本体：map 单独刷新后 index 停旧快照，审计实测
    733/1412 对滞后 1-2 天，见 docs/r2-track-score-consistency-audit-20260822.md）。
    旧校验（5 样本 top1 抽样）对 55.6% 不一致率几乎无检出力，升级为全量两两对比。
    口径：code 集合双向相等 + 交集内 track_score 全等（双方同 None = 一致灰灭）。
    排除 match_method=="self"（ETF 本体兜底注入，board_etf_map 无 key 属设计内，
    queries._self_etf_for）。任何不一致 = FAIL 阻断 deploy（§22 数据一致性铁律）。
    """
    name = "track_score_map_vs_index"
    tmap, err = _load_track_map(repo_data_dir)
    if err:
        return _fail(name, f"无法读 board_etf_map: {err}")

    idx_dir = data_dir / "index"
    files = sorted(idx_dir.glob("*-all.json")) if idx_dir.exists() else []
    if not files:
        return _fail(name, f"index 详情产物缺失: {idx_dir} 无 *-all.json")

    total = 0        # 双方可比 pair 数（含同 None）
    bad: list[tuple] = []          # 分数不等
    missing: list[tuple] = []      # 单侧缺失（快照集合不等 = 滞后）
    worst = 0.0
    for f in files:
        d, derr = _load_json(f)
        if derr or not isinstance(d, dict):
            continue
        iid = f.name[: -len("-all.json")]
        mmap = tmap.get(iid)
        if mmap is None:
            continue  # map 未收录该指数（无快照关系，如 self 注入类），非比对对象
        seen: set[str] = set()
        for e in d.get("etfs") or []:
            if not (isinstance(e, dict) and e.get("code")):
                continue
            code = e["code"]
            seen.add(code)
            if e.get("match_method") == "self":
                continue
            ref = mmap.get(code)
            if ref is None:
                missing.append((iid, code, "index有/map无"))
                continue
            a = _ts_float(e.get("track_score"))
            b = _ts_float(ref.get("track_score"))
            total += 1
            if not _ts_equal(a, b):
                diff = abs((a or 0.0) - (b or 0.0))
                worst = max(worst, diff)
                bad.append((iid, code, f"map={b} index={a}"))
        for code in mmap:
            if code not in seen:
                missing.append((iid, code, "map有/index无"))

    problems = bad + missing
    if problems:
        head = "; ".join(f"{i}/{c}({w})" if w != "index有/map无" and w != "map有/index无"
                         else f"{i}/{c} {w}" for i, c, w in problems[:3])
        more = f" 等{len(problems)}对" if len(problems) > 3 else ""
        return _fail(name, f"board_etf_map vs index 详情 {len(problems)} 对不一致"
                     f"(分数不等{len(bad)}/单侧缺失{len(missing)}, 最大分差{worst:.2f}, "
                     f"可比{total}对) = 增量门控漏依赖回归(#29): {head}{more}")
    return _ok(name, f"board_etf_map vs index 详情全量一致({len(files)} 文件/{total} 对, "
               f"含同灰灭, 容差±{_TS_EQ_TOL})")


def check_track_score_overview_vs_map(data_dir: Path, repo_data_dir: Path) -> CheckResult:
    """校验② overview vs board_etf_map 今日 pair track_score 全等（#29 配套回归哨兵）。

    overview 已进必更白名单（export.py MUST_RECOMPUTE，每次全量重算读当前 map），
    今日 pair 应恒等；不等 = 必更白名单失效回归信号（overview 停旧 map 快照）。
    排除三类设计内注入（queries.py）：
      - match_method=="self"（ETF 本体兜底，map 无 key）
      - code 不在 map 的 _bk_top 条目（#60 方案A 冻结 ETF 被 map 换代后 prepend，带冻结时旧分，
        首页 1:1 对齐回测属设计内）
      - code 在 map 且 _bk_top 为真 + 带 _bk_ts 的冻结命中条目（③ 契约：queries.py 已把 track_score
        原地覆盖为冻结分 _bk_ts，与 map 当前分非同源，豁免比对；同冻结 prepend 精神）。
    普通 _bk_top 但无 _bk_ts 的条目仍正常比对（哨兵不失效）。
    指数整体不在 map（tmap 无 key）时跳过该信号（无快照关系，防边界误报）。
    """
    name = "track_score_overview_vs_map"
    tmap, err = _load_track_map(repo_data_dir)
    if err:
        return _fail(name, f"无法读 board_etf_map: {err}")
    ov, ov_err = _load_json(data_dir / "overview.json")
    if ov_err or not isinstance(ov, dict):
        return _fail(name, f"无法读 overview.json: {ov_err or '非 dict'}")

    total = 0
    bad: list[tuple] = []
    worst = 0.0
    for s in ov.get("signals_today") or []:
        if not isinstance(s, dict):
            continue
        iid = s.get("index_id")
        mmap = tmap.get(iid)
        if not isinstance(mmap, dict):
            continue
        for e in s.get("etfs") or []:
            if not (isinstance(e, dict) and e.get("code")) or e.get("match_method") == "self":
                continue
            ref = mmap.get(e["code"])
            if ref is None:
                if e.get("_bk_top"):
                    continue  # 冻结 prepend（设计内）
                bad.append((iid, e["code"], "overview有/map无"))
                continue
            # ③ 冻结命中豁免: queries.py 已把冻结命中条目 track_score 原地覆盖为冻结分 _bk_ts,
            # 与 map 当前分非同源(实证冻结命中里绝大多数不等), 正常全等比对必 FAIL 哨兵误报 → 豁免。
            if e.get("_bk_top") and e.get("_bk_ts") is not None:
                continue
            a = _ts_float(e.get("track_score"))
            b = _ts_float(ref.get("track_score"))
            total += 1
            if not _ts_equal(a, b):
                diff = abs((a or 0.0) - (b or 0.0))
                worst = max(worst, diff)
                bad.append((iid, e["code"], f"map={b} overview={a}"))

    if bad:
        head = "; ".join(f"{i}/{c}({w})" for i, c, w in bad[:3])
        more = f" 等{len(bad)}对" if len(bad) > 3 else ""
        return _fail(name, f"overview vs board_etf_map {len(bad)} 对今日 track_score 不一致"
                     f"(最大分差{worst:.2f}, 可比{total}对) = 必更白名单失效回归信号: {head}{more}")
    return _ok(name, f"overview vs board_etf_map 今日 pair 全量一致({total} 对, "
               f"容差±{_TS_EQ_TOL})")


# T1 AI降亏特征通道（2026-08-23）：kelly_loss_features.json 存在且规格完整（E16 防静默缺失）。
# 该文件是前端 AI 降亏新键 spec-driven 谓词的唯一规格源（meta.rules，键集=loss_rules.NEW_KEYS_PROD），
# 缺失/空 rules 时前端整体不拦（诚实降级）= 过滤静默失效，故 FAIL 阻断上线。
def _load_loss_rules():
    """从 scripts/loss_rules.py 动态加载规则单一事实源（断言动态化，#43）。

    键数断言不再写死数字（d0bd31856 曾因 X1/excludeTierNone 入规格手改 20→21 即病灶：
    每次动规则要人肉改断言），改从 loss_rules.NEW_KEYS_PROD 动态推导。Path.resolve()
    解析 symlink：本脚本从 trade 直跑或经 trade-data/scripts symlink 跑都落到同一真实
    scripts/ 目录，两树同源可跑。返回 (new_keys_prod, err)；加载失败返回 err，由上层
    FAIL 显性暴露（校验器自身不可用时绝不静默跳过，§23.11 精神）。
    """
    import importlib.util
    rules_py = Path(__file__).resolve().parent / "loss_rules.py"
    if not rules_py.exists():
        return None, f"未找到 loss_rules.py(单一事实源不可用): {rules_py}"
    try:
        spec = importlib.util.spec_from_file_location("_trade_loss_rules", rules_py)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    except Exception as e:  # noqa: BLE001
        return None, f"加载 loss_rules.py 失败: {type(e).__name__}: {e}"
    return list(mod.NEW_KEYS_PROD), None


def check_kelly_loss_features(data_dir: Path) -> CheckResult:
    """校验 kelly_loss_features.json：存在 + meta.rules 键集 ≡ loss_rules.NEW_KEYS_PROD + meta.thresholds 有值。"""
    name = "kelly_loss_features"
    path = data_dir / "kelly_loss_features.json"
    data, err = _load_json(path)
    if err:
        return _fail(name, err)
    if not isinstance(data, dict):
        return _fail(name, f"kelly_loss_features.json 不是 dict: {type(data).__name__}")

    meta = data.get("meta")
    if not isinstance(meta, dict):
        return _fail(name, "meta 缺失或非 dict")

    # 键集动态推导自 scripts/loss_rules.py NEW_KEYS_PROD（=RULE_SPECS 经 MINING_TO_PROD_KEY
    # 映射的全量生产键，含 excludeTierNone/X1；gen_kelly_loss_features.py 同源写出、lab.js
    # _KELLY_LOSS_NEW_KEYS 同源）。键集全等比只比长度更强：换键不改数也能抓；增删规则只改
    # loss_rules.py 一处，此处自动跟随，根治「动规则必人肉改断言」（d0bd31856 病灶）
    new_keys, err = _load_loss_rules()
    if err:
        return _fail(name, err)
    rules = meta.get("rules")
    keys = {r.get("key") for r in rules} if isinstance(rules, list) else set()
    missing = sorted(set(new_keys) - keys)
    extra = sorted(keys - set(new_keys))
    if missing or extra:
        _m = f"{missing[:4]}{'...' if len(missing) > 4 else ''}" if missing else "无"
        _x = f"{extra[:4]}{'...' if len(extra) > 4 else ''}" if extra else "无"
        return _fail(name, f"meta.rules 键集与 loss_rules.NEW_KEYS_PROD({len(new_keys)}键)不一致"
                     f"(缺{len(missing)}: {_m}; 多{len(extra)}: {_x}；前端过滤将静默失效)")

    thresholds = meta.get("thresholds")
    if not isinstance(thresholds, dict) or not thresholds:
        return _fail(name, "meta.thresholds 缺失或空（分位阈值快照缺失）")

    features = data.get("features")
    n_feat = len(features) if isinstance(features, dict) else 0
    return _ok(name, f"rules={len(keys)}键, thresholds={len(thresholds)}项, features={n_feat}序列")


# ── P1-D2: export 导出面 ⟺ 本地在位 全量断言(2026-08-23) ─────────────────────

def _load_export_manifest(data_dir: Path):
    """从 static-site/export.py 动态加载导出清单单一事实源（P1-D2）。

    importlib 按路径加载（export.py 非包成员；其顶层 sys.path.insert(ROOT) 后
    import app.* 与本脚本同根兼容，实测加载无副作用）。刻意不在本文件抄第二份
    文件名字面量——清单漂移由 export.py main() 末尾 manifest_alignment_check
    自守，本脚本只消费。返回 (files, warn_set, dir_globs, err)；加载失败返回 err，
    由上层 FAIL 显性暴露（校验器自身不可用时绝不静默跳过，§23.11 精神）。
    """
    import importlib.util
    export_py = data_dir.parent / "export.py"
    if not export_py.exists():
        return None, None, None, f"未找到 export.py(单一事实源不可用): {export_py}"
    try:
        spec = importlib.util.spec_from_file_location("_trade_export_manifest", export_py)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    except Exception as e:  # noqa: BLE001
        return None, None, None, f"加载 export.py 失败: {type(e).__name__}: {e}"
    files = getattr(mod, "EXPORT_MANIFEST", None)
    if not isinstance(files, dict) or not files:
        return None, None, None, f"export.py 无有效 EXPORT_MANIFEST 清单: {export_py}"
    warn_set = set(getattr(mod, "EXPORT_MANIFEST_WARN", {}) or ())
    globs = list(getattr(mod, "EXPORT_MANIFEST_DIR_GLOBS", ()) or ())
    return files, warn_set, globs, None


def check_export_manifest(data_dir: Path) -> CheckResult:
    """P1-D2：export 清单全量在位断言（E16 防「生成了没上线」静默缺失盲区）。

    事故场景（docs/bug-pattern-site-audit-20260823.md D 族）：export.py 导出面
    39 个 JSON 名中 31 个不在既有校验范围（public_fund_* 12 件/futures/metrics/
    signal_stats/signal_kelly_trades 等），新数据类别静默缺失无拦截。
    单一事实源 = static-site/export.py EXPORT_MANIFEST（动态 import，不抄字面量）：
    逐名检查存在 + 非空(size>0)；目录级动态名（index/*-all 等 cfg/31 行业变量名）
    按 EXPORT_MANIFEST_DIR_GLOBS 查「至少有文件」。缺失处置分级：WARN 集内 =
    WARN（signal_kelly 两件 subprocess 失败不阻塞 export 属设计内可缺），其余
    缺失/空文件 = FAIL（每日必有，缺失=生成链断裂）。
    """
    name = "export_manifest"
    files, warn_set, globs, err = _load_export_manifest(data_dir)
    if err:
        return _fail(name, err)

    missing: list[str] = []
    empty: list[str] = []
    warn_missing: list[str] = []
    for fname in sorted(files):
        p = data_dir / fname
        if not p.exists():
            if fname in warn_set:
                warn_missing.append(fname)
            else:
                missing.append(fname)
            continue
        try:
            if p.stat().st_size == 0:
                empty.append(fname)
        except OSError as e:
            empty.append(f"{fname}({e})")

    dir_missing: list[str] = []
    dir_hits = 0
    for pat in globs:
        hits = sorted(data_dir.glob(pat)) if data_dir.is_dir() else []
        if hits:
            dir_hits += 1
        else:
            dir_missing.append(pat)

    total_named = len(files)
    if missing or empty or dir_missing:
        parts = []
        if missing:
            parts.append(f"缺失{len(missing)}件: {missing[:6]}{'...' if len(missing) > 6 else ''}")
        if empty:
            parts.append(f"空文件{len(empty)}件: {empty[:6]}{'...' if len(empty) > 6 else ''}")
        if dir_missing:
            parts.append(f"目录族无文件: {dir_missing}")
        return _fail(name, f"export 清单全量断言失败({'; '.join(parts)}); "
                     f"清单源=export.py EXPORT_MANIFEST({total_named} 具名 + "
                     f"{len(globs)} 目录族)")
    msg = (f"清单全量在位: {total_named} 个具名产物非空 + {dir_hits}/{len(globs)} "
           f"目录族有文件(单一事实源=export.py EXPORT_MANIFEST)")
    if warn_missing:
        return _warn(name, msg + f"; 设计内可缺未生成: {warn_missing}")
    return _ok(name, msg)


# ── §22 公募报告期同源（2026-11-30 P1-2）──────────────────────────────────────
# export_data 7 JSON + sw 档 JSON = 同一张公募基金卡片的 8 档展示，报告期必须同日。
PUBLIC_FUND_PERIOD_JSONS = (
    "public_fund_summary.json",
    "public_fund_holdings.json",
    "public_fund_industry.json",
    "public_fund_top20.json",
    "public_fund_asset_alloc.json",
    "public_fund_industry_fund_map.json",
    "public_fund_manuf_subind_fund_map.json",
    "public_fund_sw_industry_alloc.json",
)


def check_public_fund_report_period(data_dir: Path) -> CheckResult:
    """§22 公募 8 个 JSON 的 report_date 必须完全一致（2026-11-30 P1-2 机检兜底）。

    事故场景：export_data 的 7 JSON 原按日历季末（_latest_report_dates）取报告期，
    而 sw 档按 MAX(fund_portfolio_hold) 取——「季末+22 天」披露窗口边界前后两者可
    相差一季，前端卡片因此在无提示的情况下混期展示（P1-2）。
    修复：两处统一走 app/collector/public_fund.py::latest_report_period（DB MAX
    fund_holding_stock，空表回退日历）。本机检保证回归时 8 件产物 report_date 不漂移：
      - 任一文件 report_date 缺失/非 8 位数字 → FAIL（schema 漂移）
      - 已读到的 report_date 出现多个不同值 → FAIL（混期）
      - 部分文件缺失（其余项由 export_manifest 报）→ WARN（无法全量判定）
      - 全部缺失 → WARN（export_manifest 已 FAIL 阻断）
    """
    name = "public_fund_report_period"
    missing: list[str] = []
    bad: list[str] = []
    periods: dict[str, str] = {}
    for fname in PUBLIC_FUND_PERIOD_JSONS:
        p = data_dir / fname
        if not p.exists():
            missing.append(fname)
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            bad.append(f"{fname}({type(e).__name__})")
            continue
        rd = data.get("report_date") if isinstance(data, dict) else None
        if not isinstance(rd, str) or len(rd) != 8 or not rd.isdigit():
            bad.append(f"{fname}={rd!r}")
        else:
            periods[fname] = rd

    if bad:
        return _fail(name, f"report_date 缺失/非法: {bad}")
    if not periods:
        return _warn(name, f"公募 8 件产物均缺失, 无法判定(export_manifest 会阻断): {missing}")
    uniq = sorted(set(periods.values()))
    if len(uniq) > 1:
        detail = ", ".join(
            f"{k[len('public_fund_'):-len('.json')]}={v}" for k, v in sorted(periods.items()))
        return _fail(name, f"§22 公募 8 JSON 报告期不一致(同卡片多档混期): {detail}")
    if missing:
        return _warn(name, f"report_date 一致={uniq[0]}; 缺 {missing}(缺失由 export_manifest 另行判定)")
    return _ok(name, f"公募 8 JSON 报告期一致={uniq[0]}")


# ── changelog 与版本串一致性 ─────────────────────────────────────────────────

def check_changelog_current_version(repo_root: Path) -> CheckResult:
    """changelog.json 缺当前 index 版本串条目机检(#fix555, 2026-09-07)。

    根因: bump 版本串(main-merge.sh 统一 bump)后 changelog.json 未同步 → 线上
    「已有新版」toast 预览 loadUpdateChangelog 查 data[ver] 无条目 → 优雅降级不显示
    (用户看不到本次更新, 且无任何报错=静默漏)。同一事实两处代码副本
    (index.html lab-asset-url meta 版本串 ⟺ changelog.json 键), 靠人肉同步必漂移 → 机检兜底
    (§22 一致性精神, 与 check_task_state/check_export_manifest 同模式, FAIL 阻断上线)。

    读源: 与前端 loadUpdateChangelog/_labKellySummaryName 同一来源 = static-site/index.html
    lab-asset-url meta 的 ?v= 版本串(形如 20260907-a550)。
    FAIL 判定: 当前版本串在 changelog.json 无条目 → 阻断上线, 强制改码补条目后再发。
    """
    index = repo_root / "static-site" / "index.html"
    changelog = repo_root / "static-site" / "changelog.json"
    if not index.exists() or not changelog.exists():
        return _warn("changelog_current_version",
                     f"index.html({index.exists()}) 或 changelog.json({changelog.exists()}) 不存在, 跳过")
    idx_text = index.read_text(encoding="utf-8", errors="replace")
    m = re.search(r'meta name=["\']lab-asset-url["\'][^>]*content=["\'][^"\']*[?&]v=([^&"\']+)', idx_text)
    if not m:
        return _warn("changelog_current_version", "index.html 未找到 lab-asset-url 版本串, 跳过")
    ver = m.group(1).strip()
    try:
        data = json.loads(changelog.read_text(encoding="utf-8", errors="replace"))
    except Exception as e:
        return _fail("changelog_current_version", f"changelog.json 解析失败: {e}")
    items = data.get(ver)
    if not isinstance(items, list) or not items:
        have = sorted(k for k in data.keys() if k.startswith("20"))
        return _fail("changelog_current_version",
                     f"changelog.json 缺当前版本 {ver} 条目(现有登记: {have or '无'}) — "
                     f"bump 版本串后必须同步补 changelog 条目, 否则线上更新 toast 预览不显示(§fix555, 同 §22)")
    return _ok("changelog_current_version", f"changelog.json 已登记 {ver}")


# ── 关键文件存在性校验 ────────────────────────────────────────────────────────

def check_key_files(data_dir: Path, repo_data_dir: Path) -> list[CheckResult]:
    """校验关键文件存在性（4 类事故拦截 #4）。"""
    results = []
    for fname in KEY_FILES_STATIC:
        path = data_dir / fname
        if not path.exists():
            results.append(_fail(f"file_exists:{fname}", f"关键文件不存在: {path}"))
        else:
            results.append(_ok(f"file_exists:{fname}", fname))
    for fname in KEY_FILES_REPO_DATA:
        path = repo_data_dir / fname
        if not path.exists():
            # etf_index_map.json 缺失是 WARN（构建依赖，非部署产物）
            if fname == "etf_index_map.json":
                results.append(_warn(f"file_exists:{fname}", f"构建依赖文件不存在: {path}"))
            else:
                results.append(_fail(f"file_exists:{fname}", f"关键文件不存在: {path}"))
        else:
            results.append(_ok(f"file_exists:{fname}", fname))
    return results


# ── 全量校验编排 ──────────────────────────────────────────────────────────────

def run_all_checks(data_dir: Path, repo_data_dir: Path) -> list[CheckResult]:
    """运行全部校验函数 + 关键文件存在性校验（新增校验在 run_all_checks 末尾按
    时间序追加，历史"15 个"计数已不准确，以本函数 append 清单为准）。"""
    results = []

    # 15 个校验函数
    results.append(check_board_etf_map(repo_data_dir))
    # board_etf_map 新鲜度(2026-11-13): build 失败旧版兜底持续陈旧, 每轮 deploy 独立报警
    results.append(check_board_etf_map_fresh(repo_data_dir))
    results.append(check_overview(data_dir))
    results.append(check_sentiment_card_date(data_dir))
    results.append(check_boot(data_dir))
    results.append(check_intraday_fresh(data_dir))
    results.append(check_alert(data_dir))
    results.append(check_notifications(data_dir))
    results.append(check_schedule_stats(data_dir))
    results.append(check_fund_score(data_dir))
    results.append(check_ad_line(data_dir))
    results.append(check_a_stock(data_dir))
    results.append(check_etf_index_map(repo_data_dir))
    results.append(check_signal_kelly_backtest(data_dir))
    # #91(2026-09-06) 当日收盘对比档产物校验(存在即须 buy_price_basis=signal_day_close + 象限完整)
    results.append(check_signal_kelly_backtest_sdc(data_dir))
    # 信号 vs ETF accum_nav 滞后断链检查（2026-09-04 P0: 9/1-9/4 信号全跳 trades 停 8/31 事故补盲）
    results.append(check_signal_accum_nav_lag())
    # FAPI vs mootdx 双源互证（#102 转正条件②，2026-09-06；差异>0.5% FAIL 阻断上线）
    results.append(check_fapi_mutex())
    # accum_nav_map.json 新鲜度(#52, 净资产曲线+强平日真价共用数据源; deploy.sh 每日生成兜底)
    results.append(check_accum_nav_map_fresh(data_dir))
    # accum_nav_map.json 单日价格分布 sanity(P0-2 2026-09-09 批量同价污染事故防再犯: 全 ETF 同价=净资产曲线假涨)
    results.append(check_accum_nav_map_price_sane(data_dir))
    # per-ETF 拆分 vs 全量同源逐位对账(2026-09-17 懒加载上线前提, §5.4⑦: 拆分=同源同 dict, 漂移即 FAIL 阻断)
    results.append(check_accum_nav_split_consistency(data_dir))
    results.append(check_trade_sim_indices(data_dir))
    results.append(check_etf_since_return(data_dir))
    # #10 ETF 全史日K产物目录（export_etf_hist.py -> R2 etf/ 前缀）
    results.append(check_etf_hist(data_dir))
    # #11 基金全史净值产物目录（export_fund_nav.py -> R2 nav_bucket/ 前缀, 2026-08-25; 2026-09-23 桶化 256 桶）
    results.append(check_fund_nav(data_dir))
    # #29 track_score 跨产物一致性（2026-08-22 起两路全量对比，替代旧 5 样本三版本抽样）
    results.append(check_track_score_map_vs_index(data_dir, repo_data_dir))
    results.append(check_track_score_overview_vs_map(data_dir, repo_data_dir))
    results.append(check_a_fund_north_quarterly())
    # #257 D1(2026-10-17): fund_index_daily 最新日期新鲜度(公募 tab 预估仓位/IR-Alpha 基准,
    # 静默降级补盲——该表此前零 checker 覆盖, 停更 20260929 无任何告警)
    results.append(check_fund_index_daily())
    # T1 AI降亏特征通道（2026-08-23）：规格单源完整性（E16 防静默缺失）
    results.append(check_kelly_loss_features(data_dir))
    # P1-D2 export 导出面全量断言（2026-08-23，单一事实源=export.py EXPORT_MANIFEST，
    # E16 防「生成了没上线」31 产物盲区，见 docs/bug-pattern-site-audit-20260823.md D 族）
    results.append(check_export_manifest(data_dir))
    # §22 公募 8 JSON 报告期同源（2026-11-30 P1-2：export_data 日历 vs sw DB MAX 双源
    # 可差一季 → 同卡片静默混期；修复后 8 件 report_date 必须完全一致）
    results.append(check_public_fund_report_period(data_dir))

    # S06 动态模式快照机检（2026-08-26 接入 deploy 同链，S06 切全站默认前置条件）：
    # 委托 scripts/check_s06_state.py 四断言（A1 独立复算/A2 decision_date 防前视/
    # A3 键集对齐/A4 阈值公示单源），任一 FAIL 阻断上线（§22 同链精神）
    results.append(check_s06_state_snapshot(data_dir))

    # 次日买入计划 nextday_plan 机检（2026-09-10 F1 补入，PRD 阶段一产物）：
    # L45 数据供给四件套补「机检」件（文件存在/date 合法/结构合法/auto_trade_steps 可选），
    # 空计划 {date, empty:true} 为合法态不误报；文件缺失 = 生成器未跑 = FAIL 阻断
    results.append(check_nextday_plan(data_dir))

    # 首页历史信号冻结快照机检（2026-09-23 信号漂移根治 9a546256f 新增，P2-F3 接入校验链）：
    # schema_version/days/日期条目必需字段齐全；文件缺失 = 生成器未跑 = FAIL 阻断
    # (首页历史信号退回重算漂移, 事故级不许静默)
    results.append(check_signal_kelly_day_snapshot(data_dir))

    # #fix555 changelog 与版本串一致性（2026-09-07）：index.html lab-asset-url 版本串
    # 必须在 changelog.json 有登记，否则更新 toast「本次更新」预览静默不显示。
    # 读源与前端 loadUpdateChangelog 同一 meta；FAIL 阻断上线强制补条目(§22 一致性)。
    results.append(check_changelog_current_version(Path(__file__).resolve().parent.parent))

    # 关键文件存在性
    results.extend(check_key_files(data_dir, repo_data_dir))

    return results


def _nextday_day_expired(day: str, today) -> bool:
    """买入执行日 day 的 D+10 卖出窗口是否已过(用于 #431 过期组豁免判据)。

    过期 ⟺ (day, today] 内交易日数 >= 10。与生成器 seq5 D+10 卖出日
    `_nth_trading_day_after(trade_dates, day, 9)` 早于 today(#428 到期门槛同口径)
    在**交易日上等价**; 但当 today 为非交易日时, 本口径比「卖出日 < today」判定更严
    一天(只多报不放松, 方向安全; 审查穷举 28,710 组证实 357 例落在该边界)。

    保守护栏: 交易日历不可用 / day 无法解析 → 返回 False(不豁免, 维持完整性守卫),
    宁可多报一条真不完整, 也不在日历不可靠时放宽。today 为 datetime.date(调用方注入,
    便于测试冻结运行日, 见 L51)。
    """
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from app.calendar import calendar_available, lag_trading_days
    except Exception:  # noqa: BLE001  日历模块不可用 → 保守不豁免
        return False
    if not calendar_available():
        return False
    lag = lag_trading_days(day, today=today)
    if lag is None:
        return False
    return lag >= 10


def _nextday_steps_chain_error(steps: list, today) -> str | None:
    """校验 auto_trade_steps 每个「有买入计划」组 (date, etf_code) 的 seq 链完整性(1/2/3/5)。

    通过返回 None; 不完整返回错误消息(由调用方 _fail)。today 为 datetime.date,
    注入以便测试冻结运行日(L51 禁时敏)。

    #431 到期豁免(2026-12-25): #428 到期门槛起, 卖出日早于运行日的「过期组」生成器
    不再回填 seq2/3/5(防补出过期「待执行」卖出行), 故遗留的「过期且仅 seq1」组会永久
    停在缺链状态。若仍按 1/2/3/5 强判, 一旦出现即**每轮 deploy 多一条告警噪声**
    (nextday_plan 属告警级 ALERT_ONLY_CHECKS, deploy.sh rc=3 只告警不阻断、继续部署;
    实际影响=告警噪声而非断部署)。这类组是已过 D+10 卖出窗口的历史持仓, 再补也无
    「可执行」意义, 予以豁免。**不放松真实守卫**: 未到期组仍严格要求 1/2/3/5;
    日历不可用时不豁免(见 _nextday_day_expired)。

    #436(2026-12-25, 原 Known-issue 审查 P3 收口): 分组口径由「执行日 date」并集改为
    **(date, etf_code) 组**, 与生成器 date|etf 组口径一致(`_build_steps_for_plan` 每计划
    条目写整链、`_backfill_missing_seqs` 按 date|etf 组补链; 幂等按键也是 buy_date+etf_code)。
    旧并集口径下, 同日多 ETF 时「A 组缺 seq2、B 组有」会被 B 组补集掩盖而漏报。豁免仍
    **逐组**生效: 过期判据只看该组 date, 过期组各自跳过, 不影响未到期组。
    不完整时逐个组报(最多列前 3 组 + 总组数), 便于一次定位。
    """
    groups: dict[tuple[str, str], dict] = {}
    for st in steps:
        if not isinstance(st, dict):
            continue
        day = str(st.get("date") or "")
        if not day:
            continue
        etf = str(st.get("etf_code") or "")
        g = groups.setdefault((day, etf), {"seqs": set(), "has_buy": False})
        g["seqs"].add(int(st.get("seq") or 0))
        if (st.get("action") or "buy") != "sell":
            g["has_buy"] = True

    errors = []
    for day, etf in sorted(groups):
        g = groups[(day, etf)]
        if not g["has_buy"]:
            continue  # 纯卖出行(独立卖出日)不要求完整买入链
        missing = [s for s in (1, 2, 3, 5) if s not in g["seqs"]]
        if not missing:
            continue
        if _nextday_day_expired(day, today):
            continue  # 过期组逐组豁免(生成器不再补, 见 docstring)
        errors.append(f"执行日 {day} ETF {etf or '(无etf_code)'} 缺 seq{missing} "
                      f"(应有 1/2/3/5, 实有 {sorted(g['seqs'])})")
    if errors:
        head = "; ".join(errors[:3])
        more = f"; …等共 {len(errors)} 组" if len(errors) > 3 else ""
        return f"auto_trade_steps.json seq 链不完整 {len(errors)} 组: {head}{more}"
    return None


def check_nextday_plan(data_dir: Path) -> CheckResult:
    """nextday_plan.json 盘后产物机检（2026-09-10 PRD 阶段一产物，F1 接入校验链）。

    L45 数据供给四件套补「机检」件：文件存在 + date 字段合法(当前交易日或下一交易日) +
    结构合法({date, plan[]|empty:true})。auto_trade_steps.json 存在则校验 schema_version()v1)+steps 数组。
    空计划 {date, empty:true} 为合法态(无信号日正常状态, 不误报)。文件不存在 = FAIL：
    次日买入计划未生成, 前端 T+1 无参考(生成器同链 s06 先例, 缺失=事故级不许静默)。
    """
    name = "nextday_plan"
    # 2026-10-21: 本地待上传副本优先(生成器先写本地再自传 R2; 只读 R2 = 自锁, 见 _load_local_first)
    data, err, _src = _load_local_first(data_dir, "nextday_plan.json")
    if err:
        return _fail(name, f"{err} (nextday_plan_generator.py 云上盘后未生成?)")
    if not isinstance(data, dict):
        return _fail(name, f"nextday_plan.json 不是 dict: {type(data).__name__}")

    # date 字段合法性: 当前交易日或下一交易日 (YYYYMMDD, 容忍跨日/节假历史日期)
    d = data.get("date")
    try:
        import datetime as _dt
        dt_val = _dt.datetime.strptime(str(d).strip(), "%Y%m%d").date()
    except (ValueError, TypeError, AttributeError):
        return _fail(name, f"date 字段非 YYYYMMDD: {d!r}")
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from app.calendar import is_trading_day, last_trading_day
        _today = _dt.date.today()
        allowed = {last_trading_day(_today)}          # 当前交易日(最近一个 <=today)
        # 上一交易日: 生成器交易日 22:30 跑, 周一 17:50 deploy 时文件仍是上周五 date(容忍)
        allowed.add(last_trading_day(_today - _dt.timedelta(days=1)))
        # 下一交易日: 沿日历向前找第一个交易日 (max 15 天跨长假)
        nxt = _today
        for _ in range(16):
            nxt += _dt.timedelta(days=1)
            if is_trading_day(nxt):
                allowed.add(nxt.strftime("%Y%m%d").zfill(8))
                break
        allowed_dates = {str(x) for x in allowed}
        allowed_dates.add(_today.strftime("%Y%m%d"))
        if dt_val.strftime("%Y%m%d") not in allowed_dates:
            return _fail(name, f"date={d} 不是最近交易日/当前交易日/下一交易日 (允许={sorted(allowed_dates)})")
    except Exception as e:
        # 交易日历不可用: 退化为 7 天内宽限 (timestamp 校验, 避免假期误报)
        if (datetime.now().date() - dt_val).days > 7:
            return _fail(name, f"date={d} 距今天 {(datetime.now().date() - dt_val).days} 天 (>7, 交易日历不可用退化校验)")

    # auto_trade_steps.json 可选校验 (空计划时不生成, 存在即须 schema_version=v1 + steps 数组)
    # 数据源=本地优先(同 nextday_plan, 治自锁); 本地与 R2 都无(HTTP 404)=生成器未写
    # (空计划日正常态)跳过, 其他拉取失败=显式 FAIL 不静默(网络问题≠「未生成」)。
    _steps_local = data_dir / "auto_trade_steps.json"
    if _steps_local.exists():
        steps_data, steps_err = _load_json(_steps_local)
        if steps_err:
            return _fail(name, f"auto_trade_steps.json 本地副本损坏: {steps_err}")
    else:
        steps_data, steps_err = _fetch_r2_json("auto_trade_steps.json")
        if steps_err:
            if "HTTP 404" in steps_err:
                steps_data = None   # 空计划日线上无此文件=跳过可选校验
            else:
                return _fail(name, f"auto_trade_steps.json: {steps_err}")
    if steps_data is not None:
        sdata = steps_data
        if not isinstance(sdata, dict):
            return _fail(name, f"auto_trade_steps.json 不是 dict: {type(sdata).__name__}")
        if sdata.get("schema_version") != "v1":
            return _fail(name, f"auto_trade_steps.json schema_version={sdata.get('schema_version')!r} != v1")
        steps = sdata.get("steps")
        if not isinstance(steps, list):
            return _fail(name, f"auto_trade_steps.json steps 不是数组: {type(steps).__name__}")
        # #98 补: steps 数组非空(生成器每次作业后 auto_trade_steps 应含执行链;
        #  空数组=生成器异常态「有写入但无任何 execute 链」, 不许静默)
        if not steps:
            return _fail(name, "auto_trade_steps.json steps 为空数组(生成器应含 ≥1 执行链, 空=异常)")
        # 每步结构抽查: date(执行日)/seq/action 必备, 缺=结构退化
        for i, st in enumerate(steps[:5]):
            if not isinstance(st, dict):
                return _fail(name, f"auto_trade_steps.json steps[{i}] 不是 dict: {type(st).__name__}")
            for f in ("date", "seq", "action"):
                if f not in st:
                    return _fail(name, f"auto_trade_steps.json steps[{i}] 缺字段: {f}")
        # reviewer P2 ⑥(2026-09-12): seq 链完整性 — 每个有买入计划的 (date, etf) 组须覆盖
        # 标准行为链 seq1(09:15挂单)/seq2(09:25竞价)/seq3(14:57兜底)/seq5(D+10卖出)。
        # 缺任一环 = 前端时间线推进断链(如只有 seq1 无 seq2/3 = 只有挂单提示没有后续判定),
        # 生成器回填历史持仓时"只有 seq1 老行"是预期中间态(迁移补行会补全), 但当前产物不完整仍 FAIL。
        # #431(2026-12-25): 过期组(卖出窗口已过)豁免; #436: 分组按 (date, etf) 组校验。
        # 细则见 _nextday_steps_chain_error。
        _chain_err = _nextday_steps_chain_error(steps, datetime.now().date())
        if _chain_err:
            return _fail(name, _chain_err)

    # 结构合法: {date, plan[]} 或 {date, empty:true}
    has_empty = data.get("empty") is True
    plan = data.get("plan")
    if has_empty:
        # empty:true 时 plan 允许缺省/空数组
        if plan is not None and not isinstance(plan, list):
            return _fail(name, f"empty:true 但 plan 非数组: {type(plan).__name__}")
        return _ok(name, f"空计划(empty:true) date={d}")
    if not isinstance(plan, list):
        return _fail(name, f"plan 不是数组: {type(plan).__name__} (且无 empty:true)")
    if not plan:
        return _fail(name, "plan 为空数组且无 empty:true (异常态, 生成器应写 {date, empty:true})")
    # 计划条目结构抽查
    need_fields = ("etf_code", "etf_name", "prev_close", "amount", "signal", "buy_date")
    for i, item in enumerate(plan[:5]):
        if not isinstance(item, dict):
            return _fail(name, f"plan[{i}] 不是 dict: {type(item).__name__}")
        missing = [f for f in need_fields if f not in item]
        if missing:
            return _fail(name, f"plan[{i}] 缺字段: {missing}")

    return _ok(name, f"计划条目={len(plan)} date={d}")


def check_signal_kelly_day_snapshot(data_dir: Path) -> CheckResult:
    """首页历史信号冻结快照机检（2026-09-23 信号漂移根治 9a546256f 新增，P2-F3 接入校验链）。

    背景: 首页历史信号「T+1 晚到数据重算漂移」根治 = 固化时点快照
    signal_kelly_day_snapshot.json（nextday_plan_generator.py 22:30 盘后生成,
    与 nextday_plan 同批 upload-data-files 推 R2 data/ 前缀）。前端读快照定格的 top-K 排序,
    已固化日期不随每日重算覆盖（固化即定格）。
    L45 数据供给四件套补「机检」件: 结构校验 schema_version 存在 + days 为 dict +
    每个日期条目数组逐条必需字段(index_id/signal/etf_code/etf_name/track_score)齐全。
    数据源=线上 R2(与 nextday_plan 同链云上生成, 生产权威); 文件缺失(HTTP 404)=
    生成器未跑/未推 R2 = FAIL 阻断(首页历史信号退回重算漂移, 事故级不许静默)。
    """
    name = "signal_kelly_day_snapshot"
    # 2026-10-21: 本地优先(同 nextday_plan 自锁修法)
    data, err, _src = _load_local_first(data_dir, "signal_kelly_day_snapshot.json")
    if err:
        return _fail(name, f"{err} (nextday_plan_generator.py 云上盘后未生成快照?)")

    if not isinstance(data, dict):
        return _fail(name, f"signal_kelly_day_snapshot.json 不是 dict: {type(data).__name__}")
    if "schema_version" not in data:
        return _fail(name, "signal_kelly_day_snapshot.json 缺 schema_version 字段")
    days = data.get("days")
    if not isinstance(days, dict):
        return _fail(name, f"days 不是 dict: {type(days).__name__} (快照应含 schema_version + days 日期映射)")

    # 每个日期条目逐条抽查: 数组 + 必需字段齐全(index_id/signal/etf_code/etf_name/track_score)
    need_fields = ("index_id", "signal", "etf_code", "etf_name", "track_score")
    n_days = len(days)
    n_recs = 0
    bad = []
    for day, recs in sorted(days.items()):
        if not isinstance(recs, list):
            bad.append(f"{day}: 非数组 {type(recs).__name__}")
            continue
        for i, rec in enumerate(recs[:5]):
            if not isinstance(rec, dict):
                bad.append(f"{day}[{i}]: 不是 dict {type(rec).__name__}")
                continue
            missing = [f for f in need_fields if f not in rec]
            if missing:
                bad.append(f"{day}[{i}]: 缺字段 {missing}")
        n_recs += len(recs)
    if bad:
        return _fail(name, f"快照结构异常: {'; '.join(bad[:3])}")

    if n_days == 0:
        return _fail(name, "days 为空 dict(首页历史信号无固化日期, 快照未生成?)")

    return _ok(name, f"schema_version={data.get('schema_version')} days={n_days} 条={n_recs}")


def check_s06_state_snapshot(data_dir: Path, timeout: int = 300) -> CheckResult:
    """S06 快照(kelly_mode_s06_state.json)机检（2026-08-26 接入 deploy 校验链；2026-09-19 分级）。

    两级互证(2026-09-19 reviewer 证伪补强, 防「带病快照穿透 deploy」):
      ① 本地 data_dir 存在 kelly_mode_s06_state.json **且 coverage_end 新鲜(近 7 交易日)** →
         即云上工作区=将上传版本, 继续跑 scripts/check_s06_state.py 子进程 A1-A6 完整互证
         (A1 独立第二实现复算 / A2 decision_date 防前视 / A3 两基座+s06 预设键集 /
          A4 阈值与生成器常量+公示文案单源 / A5 锁死不变式 / A6 前段元数据)。exit!=0 → FAIL。
         ①b #188(2026-10-05): 本地新鲜时追加一次 R2 用户可见副本 coverage_end 比对 ——
         本地新鲜≠线上新鲜(本地短路只验「将上传版本」, 不看 R2 是否已同步)。不一致/取回失败
         只 WARN 不 FAIL(deploy.sh L324 先于 R2 上传执行, FAIL 会 abort deploy → 死锁)。
      ② 本地快照缺失或过期(如本机 09-11 旧残留) → 降级查线上 R2 现役快照新鲜度+结构合法
         (校验用户真实看到的线上版本)。
    两级都不静默 PASS：本地新鲜 → A1-A6 任一断言 FAIL 即 FAIL；本地缺失/过期 →
    R2 拉取失败/JSON 解析失败/结构退化/coverage_end 过期也 FAIL。本地快照解析失败 =
    将上传版本损坏 → 直接 FAIL 不降级(降级会查 R2 健康版掩盖本地带病产物)。
    """
    name = "s06_state"
    snap_path = data_dir / "kelly_mode_s06_state.json"
    local_fresh = False
    if snap_path.exists():
        snap_local, serr = _load_json(snap_path)
        if serr:
            return _fail(name, f"S06 本地快照解析失败: {serr} (将上传版本损坏, 不许降级掩盖)")
        if not isinstance(snap_local, dict):
            return _fail(name, f"S06 本地快照不是 dict: {type(snap_local).__name__}")
        cov_end = str(snap_local.get("coverage_end") or "")
        days = _lag_trading_days(cov_end)
        if days is None:
            return _fail(name, f"S06 本地快照 coverage_end 格式异常: {cov_end!r}")
        local_fresh = days <= STALE_DAYS_FAIL

    if local_fresh:
        # ── ① 本地新鲜 → A1-A6 完整互证(校验「将上传的快照」本身逐位正确) ──
        script = Path(__file__).resolve().parent / "check_s06_state.py"
        if not script.exists():
            return _fail(name, f"机检脚本缺失: {script}")
        repo_root = data_dir.parent.parent   # static-site/data -> 仓根
        cmd = [sys.executable, str(script), "--repo", str(repo_root), "--data-repo", str(repo_root)]
        if _deploy_mode:
            # 与 a2ad36b8f^ 原语义一致: 17:50 链内 deploy 时因子已更新到 T 而快照仍为昨晚
            # (coverage_end=T-1), 给显式容差 --allow-lag-days 1; 缺失/解析失败/超容差/结构
            # 不一致仍硬阻断。日常新鲜度由 check_s06_freshness 兜底。
            cmd += ["--allow-lag-days", "1"]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return _fail(name, f"check_s06_state.py 超时(>{timeout}s)，疑似 index-all 异常巨大")
        tail = ((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()
        summary = " | ".join(l.strip() for l in tail if "[FAIL]" in l or l.strip().startswith("✗"))[:400]
        if proc.returncode != 0:
            return _fail(name, f"check_s06_state.py rc={proc.returncode}: {summary or '详见该脚本输出'}")
        ok_line = next((l.strip() for l in tail if l.strip().startswith("✓")), "")
        ok_line = ok_line or "A1-A6 互证 PASS"
        # ── ①b #188 (2026-10-05) 本地新鲜 ≠ 用户可见副本新鲜 ──
        # 定位: 旧实现「本地新鲜就短路只验本地」, 完全不看 R2/用户侧是否已同步。s06 20:35 独立
        # 上传链若被杀(R2 段未执行), 本地天天新鲜而 R2 停更, 本函数仍打 ✓ → 09-29~10-04 六天
        # deploy 全假绿(用户可见副本旧版, 直到 10-04 周日全量才补)。故本地新鲜时追加一次 R2
        # coverage_end 比对。**只 WARN 不 FAIL**: 本函数在 deploy.sh L324 先于 R2 上传执行,
        # FAIL 会 abort deploy → R2 永不上传 → 死锁(不能自救); WARN 由 deploy 输出可见 +
        # deploy 侧 verify-r2 独立链产物告警(verify_r2_standalone_stale)兜底。
        _r2snap, _e = _fetch_r2_json("kelly_mode_s06_state.json", timeout=min(timeout, 30))
        if _e:
            return _warn(name, f"{ok_line}；但 R2 用户可见副本取回失败: {_e} "
                               f"(本地新鲜≠线上新鲜, 疑 s06 20:35 上传链被杀, 见 #188)")
        if not isinstance(_r2snap, dict):
            return _warn(name, f"{ok_line}；但 R2 用户可见副本结构异常({type(_r2snap).__name__}), "
                               f"本地新鲜≠线上新鲜, 见 #188")
        _r2cov = str(_r2snap.get("coverage_end") or "")
        if _r2cov != cov_end:
            return _warn(name, f"{ok_line}；但 R2 用户可见副本 coverage_end={_r2cov or '(缺)'} ≠ 本地 "
                               f"{cov_end}(本地新鲜≠线上新鲜, 疑 s06 20:35 上传链被杀; "
                               f"verify-r2 会补传, 见 #188)")
        return _ok(name, f"{ok_line}；R2 副本 coverage_end={_r2cov} 与本地一致")

    # ── ② 本地缺失/过期 → 降级查线上 R2 现役快照(用户真实看到的数据) ──
    snap, err = _fetch_r2_json("kelly_mode_s06_state.json", timeout=min(timeout, 30))
    if err:
        return _fail(name, f"{err} (gen_kelly_mode_s06_state.py 云上未生成? 见 s06_snapshot.sh)")
    if not isinstance(snap, dict):
        return _fail(name, f"线上 S06 快照不是 dict: {type(snap).__name__}")

    # 结构合法：daily 非空 + 关键字段在位（防「生成了但结构退化」静默）
    daily = snap.get("daily")
    if not isinstance(daily, list) or not daily:
        return _fail(name, "线上 S06 快照 daily 为空或缺失")
    need_fields = ("threshold", "confirm_days", "min_hold_days", "on_base", "off_base",
                   "coverage_start", "coverage_end")
    missing = [f for f in need_fields if f not in snap]
    if missing:
        return _fail(name, f"线上 S06 快照缺关键字段: {missing}")

    # 新鲜度：coverage_end(YYYYMMDD) 距今 > STALE_DAYS_FAIL = FAIL；> STALE_DAYS_WARN = WARN。
    # 快照 20:35 生成时 coverage_end=T-1(与 --allow-lag-days 1 同口径), 故 WARN 阈值取
    # STALE_DAYS_WARN+1 与 alert 相同(允许跨日); 日常新鲜度仍由 check_s06_freshness 交易日兜底。
    cov_end = str(snap["coverage_end"])
    days = _lag_trading_days(cov_end)
    if days is None:
        return _fail(name, f"线上 S06 快照 coverage_end 格式异常: {cov_end!r}")
    if days > STALE_DAYS_FAIL:
        return _fail(name, f"线上 S06 快照 coverage_end={cov_end} 滞后 {days} 交易日 > {STALE_DAYS_FAIL} 交易日")
    if days > STALE_DAYS_WARN + 1:
        return _warn(name, f"线上 S06 快照 coverage_end={cov_end} 滞后 {days} 交易日")

    gen_at = snap.get("generated_at") or snap.get("updated_at") or "?"
    return _ok(name, f"线上快照 coverage {snap['coverage_start']}~{cov_end} days={len(daily)} "
                     f"on={snap['on_base']}/off={snap['off_base']} generated_at={gen_at}")


def run_single_file_check(path: Path) -> CheckResult:
    """对单文件做基本校验（存在 + JSON 可解析）。"""
    name = f"single:{path.name}"
    data, err = _load_json(path)
    if err:
        return _fail(name, err)
    if isinstance(data, dict):
        n = len(data)
        return _ok(name, f"dict, {n} keys")
    if isinstance(data, list):
        return _ok(name, f"list, {len(data)} items")
    return _ok(name, f"{type(data).__name__}")


# ── 路径自动检测 ──────────────────────────────────────────────────────────────

def detect_dirs(data_dir_arg: str | None) -> tuple[Path, Path]:
    """检测 static-site/data/ 和 data/ 路径。

    优先级：
    1. --data-dir 参数
    2. REPO 环境变量（deploy.sh 设置）
    3. 脚本所在仓库的 static-site/data/
    4. 当前工作目录的 static-site/data/
    """
    if data_dir_arg:
        data_dir = Path(data_dir_arg).absolute()
        # repo_data_dir = data_dir 的上两级 / "data"
        repo_root = data_dir.parent.parent  # static-site/data -> repo root
        repo_data_dir = repo_root / "data"
        return data_dir, repo_data_dir

    # REPO 环境变量（deploy.sh 设置）
    repo_env = os.environ.get("REPO")
    if repo_env:
        repo_root = Path(repo_env).absolute()
        data_dir = repo_root / "static-site" / "data"
        repo_data_dir = repo_root / "data"
        if data_dir.exists():
            return data_dir, repo_data_dir

    # 脚本所在仓库（scripts/ 的上两级 = 代码根; #384 批5: 这是「代码仓自带产物」兜底探针,
    # 主解析已委托 data_root()(见上 detect_dirs), 此处只扫代码仓内是否也有产物, 保留代码根语义）。
    script_root = Path(__file__).resolve().parent.parent
    data_dir = script_root / "static-site" / "data"
    repo_data_dir = script_root / "data"
    if data_dir.exists():
        return data_dir, repo_data_dir

    # 数据根兜底(#384 批4): 布局派生数据树, 不再写死机器路径
    derived_root = data_root()
    trade_data_dir = derived_root / "static-site" / "data"
    if trade_data_dir.exists():
        return trade_data_dir, derived_root / "data"

    # 当前工作目录兜底
    cwd = Path.cwd()
    return cwd / "static-site" / "data", cwd / "data"


# ── CLI ───────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="数据产物校验脚本 - 拦截 4 类线上事故",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
退出码:
  0 = 全通过(含 warn)
  1 = 有 fail(阻断级; 或非 deploy 模式下任一 fail, 手动排查用)
  2 = 有 warn 且 --strict
  3 = --deploy-mode 下**只有告警级** fail(不阻断部署, 由 deploy.sh 发告警)
        """,
    )
    parser.add_argument("--file", metavar="PATH", help="单文件校验（存在 + JSON 可解析）")
    parser.add_argument("--strict", action="store_true", help="warn 当 fail（exit 1，手动排查用）")
    parser.add_argument("--deploy-mode", action="store_true",
                        help="deploy 接入模式（仅 fail 阻断 deploy，warn 不阻断）")
    parser.add_argument("--data-dir", metavar="DIR", help="指定 static-site/data/ 路径")
    parser.add_argument("--summary-file", metavar="PATH",
                        help="把结果分级明细写成 JSON(deploy.sh 据此拼告警正文; 2026-10-21)")
    parser.add_argument("--fundnav-stale-probe", action="store_true",
                        help="只探测 nav_bucket 是否「DB 领先产物」(deploy 自愈 C1 用): "
                             "exit 3=命中(可自愈重出) / exit 0=未命中或无法判定")
    parser.add_argument("--fundnav-failed-summary", metavar="PATH", help="显式复验首轮失败对象")
    parser.add_argument("--fundnav-verify-failed", action="store_true", help="只复验首轮失败对象")
    args = parser.parse_args()
    if args.fundnav_verify_failed and (not args.data_dir or not args.fundnav_failed_summary):
        parser.error("--fundnav-verify-failed requires --data-dir and --fundnav-failed-summary")
    if args.fundnav_failed_summary and not args.data_dir:
        parser.error("--fundnav-failed-summary requires --data-dir")
    targets = None
    if args.fundnav_failed_summary:
        try:
            targets = _load_fundnav_failed_summary(args.fundnav_failed_summary, Path(args.data_dir))
        except (OSError, ValueError, TypeError) as e:
            print(f"首轮 summary 不可用: {e}", file=sys.stderr)
            return 1
    if args.fundnav_verify_failed:
        if targets is None:
            return 1
        result = _check_fundnav_known(Path(args.data_dir).resolve(), targets)
        print_result(result)
        return determine_exit_code([result], False)


    # --strict: warn 当 fail (exit 2) 手动排查用
    # --deploy-mode: 只 fail 阻断 (exit 1), warn 不阻断 (exit 0) -- 避免预存在 warn 阻塞所有 deploy
    strict = args.strict
    if args.deploy_mode:
        global _deploy_mode
        _deploy_mode = True

    # nav_bucket「DB 领先产物」探针(deploy 自愈 C1, 2026-10-13): 三态退出碼见 help
    if args.fundnav_stale_probe:
        _probe_data_dir, _ = detect_dirs(args.data_dir)
        rc, reason = probe_fund_nav_db_ahead(_probe_data_dir, targets=targets)
        print(f"[fundnav-stale-probe] rc={rc} {reason}")
        return rc

    # 单文件模式
    if args.file:
        path = Path(args.file).absolute()
        result = run_single_file_check(path)
        print_result(result)
        return determine_exit_code([result], strict, deploy_mode=args.deploy_mode)

    # 全量校验
    data_dir, repo_data_dir = detect_dirs(args.data_dir)
    print(f"=== 数据产物校验 ===")
    print(f"  data_dir:       {data_dir}")
    print(f"  repo_data_dir:  {repo_data_dir}")
    print()

    if not data_dir.exists():
        print(f"✗ data_dir 不存在: {data_dir}")
        return 1

    results = run_all_checks(data_dir, repo_data_dir)
    if targets is not None:
        results.append(_check_fundnav_known(data_dir, targets))

    # 打印结果
    for r in results:
        print_result(r)

    # 汇总
    fails = [r for r in results if r.status == CheckResult.FAIL]
    warns = [r for r in results if r.status == CheckResult.WARN]
    oks = [r for r in results if r.status == CheckResult.OK]
    blocking_fails = [r for r in fails if r.blocking]
    alert_fails = [r for r in fails if not r.blocking]

    print()
    print(f"=== 汇总: {len(oks)} ok / {len(warns)} warn / {len(fails)} fail "
          f"(阻断级 {len(blocking_fails)} / 告警级 {len(alert_fails)}) ===")

    rc = determine_exit_code(results, strict, deploy_mode=args.deploy_mode)
    if args.summary_file:
        _write_summary(args.summary_file, results, rc, deploy_mode=args.deploy_mode)
    return rc


def print_result(r: CheckResult):
    """打印单个校验结果(FAIL 明标阻断级/告警级, 便于 deploy 日志一眼分辨)。"""
    if r.status == CheckResult.OK:
        print(f"  ✓ {r.name}: {r.msg}")
    elif r.status == CheckResult.WARN:
        print(f"  ⚠ {r.name}: {r.msg}")
    elif r.status == CheckResult.FAIL:
        _tag = "阻断级" if r.blocking else "告警级"
        print(f"  ✗[{_tag}] {r.name}: {r.msg}")


def _write_summary(path: str, results: list[CheckResult], rc: int,
                   deploy_mode: bool = False) -> None:
    """把分级明细写 JSON(原子写), 供 deploy.sh 拼「连续失败/告警级不阻断」告警正文。"""
    fails = [r for r in results if r.status == CheckResult.FAIL]
    payload = {
        "fundnav_context": next((r.fundnav_context for r in results
                                 if getattr(r, "fundnav_context", None) is not None), None),
        "fundnav_failed_items": [t for r in results for t in getattr(r, "fundnav_failed_items", [])],
        "rc": rc,
        "deploy_mode": deploy_mode,
        "ok": len([r for r in results if r.status == CheckResult.OK]),
        "warn": len([r for r in results if r.status == CheckResult.WARN]),
        "fail_total": len(fails),
        "blocking_fails": [{"name": r.name, "msg": r.msg} for r in fails if r.blocking],
        "alert_only_fails": [{"name": r.name, "msg": r.msg} for r in fails if not r.blocking],
        "alert_only_grade_rules": ALERT_ONLY_CHECKS,
    }
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)
    except Exception as e:  # noqa: BLE001 - 汇总文件写失败不得改变校验结论
        print(f"[summary] 写入失败(不影响校验结论): {e}", file=sys.stderr)


def determine_exit_code(results: list[CheckResult], strict: bool,
                        deploy_mode: bool = False) -> int:
    """根据结果 + 分级决定退出码(2026-10-21 部署闸门分级)。

    - 阻断级 fail → 1(任何模式都阻断: 用户会看到错数据)
    - 仅告警级 fail:
        · --deploy-mode → 3(不阻断, deploy.sh 发告警; 旧行为会 exit=1 掐断整链)
        · 非 deploy 模式 → 1(手动排查仍要看见问题)
    - warn + --strict → 2; 其余 0
    """
    fails = [r for r in results if r.status == CheckResult.FAIL]
    warns = [r for r in results if r.status == CheckResult.WARN]
    blocking_fails = [r for r in fails if r.blocking]
    alert_fails = [r for r in fails if not r.blocking]

    if blocking_fails:
        return 1
    if alert_fails:
        return 3 if deploy_mode else 1
    if warns and strict:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
