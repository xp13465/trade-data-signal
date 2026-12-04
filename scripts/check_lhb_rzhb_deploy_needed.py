#!/usr/bin/env python3
"""check_lhb_rzhb_deploy_needed.py — 龙虎榜/两融兜底轮是否还需要重新 deploy（2026-12-03）

【为什么需要它（把期货兜底守卫推广到 lhb/rzhb）】
  期货链已在 2026-12-03 加了「兜底轮内容没变且已成功部署 → 跳过重复 deploy」守卫
  （scripts/check_futures_deploy_needed.py + docs/ops/futures-fallback-skip-deploy-20261203.md）。
  lhb（18:50 主跑 + 19:30 兜底）与 rzhb（08:00，若重跑/兜底）是同一模式：采集脚本只要
  `ok>0`（lhb）/`has_today`（rzhb）就**无条件重跑全量 export+deploy**。重复轮采到同一批数据时，
  这条全量 export 会落进其他链（turnover 21:25 写 boot/overview、fund_nav 自愈 21:27-21:32）
  的并发写窗口，复现 12-02 21:34 那类 `track_score_map_vs_index` 校验竞态，且纯属冗余计算。

【判据：两条同时成立才跳过重复 deploy（缺一即按原逻辑 deploy，fail-safe）】
  A. 内容没变：两条链写入的指标，**已发布产物**与 DB 逐位一致（两处都要比对）：
     A1 overview.json —— 用 export 同一套函数现算 queries.overview 载荷，与
        `$REPO/static-site/data/overview.json` **逐字段一致**（规范化 JSON 后 SHA-256 比对；
        先剔除**易变字段** `collected_at` / `collect_health` / `signals_meta`，它们由采集
        时间/墙钟决定，与数据无关）。overview 承载 lhb_count / a_fund_margin 的 KPI 卡值、
        6 个月 sparkline 与 cross_market 情绪分。
     A2 a-stock-all.json —— lhb_count / lhb_inst_net / a_fund_margin 的**日序列**实际由
        queries.a_stock 写入 `a-stock-{3m,6m,1y,3y,5y,all}.json`，前端「大盘→A股」的
        龙虎榜/资金面分组图直接渲染它们（`static-site/app.js` 的 "龙虎榜"/"资金面" 分组。
        **overview 不承载这些序列**，只带 KPI 当日值）。本守卫用 export 同一套
        `queries.metric_series(*range_for("all"))` 现算受管指标序列，与磁盘
        a-stock-all.json 中同指标 `metrics[id].data` **逐位比对**（不写第二套哈希/序列实现）。
        `all` 是各短区间的超集 ⇒ all 一致即可推知 3m/6m/1y/3y/5y 的同指标切片一致。
        受管指标从 config 动态派生：`group=lhb` 的全部指标 + `func` 以 `stock_margin`
        开头（即两市融资余额，当前 sse/szse，新增/换源如 stock_margin_bse 自动纳入），
        与 rzhb_backfill.sh 的现有语义（sse/szse）一致且无需改脚本。
  B. 已成功部署：`$REPO/data/deploy_fail_state.json` 的 `last_success_at` **不早于**
     overview.json 与 a-stock-all.json 的**最大 mtime** —— 即「磁盘上这版产物本身已经随
     一次成功的 deploy 上线」。只做 A 不够：若上一轮 export 写完文件但 git push 失败，
     A 也会成立（文件被改写但没上线），此时必须重跑 deploy；B 用 deploy 成功时间戳堵住这个洞。

【已知口径（诚实标注，2026-12-03 审查 F1 修正）】
  - 若这些指标将来改由**其他**产物承载，而 overview / a-stock-all 都不再随之变化，A 会
    **漏判 → 跳过部署**，新产物滞后到下一次 deploy。失效方向是「漏判跳过」，不是「总是
    deploy（安全）」：新增承载产物时必须同批把该产物加入 ARTIFACTS 并纳入序列比对（或改
    判据），不能默认此处多部署无害。
  - 深历史修订（>6 个月）由 a-stock-all 的全历史序列（2010 起）覆盖，不再受 overview
    6 个月 sparkline 窗口限制。
  - `lhb_inst_net` 今日即有用户可见展示位（前端「龙虎榜」分组图的「机构」曲线）；早期
    实现据此误称「无下游展示位/唯一载体」，已在本判据与文档中纠正。

【退出码】0 = 无需 deploy（跳过） / 1 = 需要 deploy（有变化 / 产物缺失 / 状态缺失 /
  载荷计算失败，一律按需部署）。

【逃生开关】由调用方 shell 判定（LHB_DEPLOY_GUARD_DISABLE=1 / RZHB_DEPLOY_GUARD_DISABLE=1
  强制走原逻辑），本脚本自身不读环境变量，保持纯判定。

【自测】scripts/tests/test_lhb_rzhb_skip_deploy_20261203.py（纯函数 + 临时库/临时目录 + shell 接线）。

【用法】
  python scripts/check_lhb_rzhb_deploy_needed.py --chain lhb \
      --data-dir "$REPO/static-site/data" --state-file "$REPO/data/deploy_fail_state.json"
  （--data-dir / --state-file 可省略：默认随 pick_repo.data_root() 派生；--chain 只影响日志前缀）
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# 复用期货守卫已落地的公共部分（canonical/digest/状态时间戳比较），避免第二份实现漂移：
# - canonical_json / digest：规范化序列化 + SHA-256
# - deployed_after_write：last_success_at 与产物 mtime 的判定（B 判据）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_futures_deploy_needed import (  # noqa: E402
    SUCCESS_TS_FMT,  # noqa: F401 - 供自测断言复用
    canonical_json,
    deployed_after_write,
    digest,
)

# B 判据要核的已发布产物：overview（KPI/sparkline/情绪分）+ a-stock-all（两条链指标的
# 全历史日序列，前端龙虎榜/资金面分组图直接渲染）。任一缺失/坏文件 ⇒ 按需要 deploy。
ARTIFACTS = ("overview.json", "a-stock-all.json")

# 两融链写入的抓取函数前缀（config.indicators.yaml 里 func 字段）；与同 group=lhb 的指标一起
# 组成「本守卫必须比对的受管指标集」。用前缀而非枚举集合：新增/换源（如 stock_margin_bse）
# 自动纳入，避免与 rzhb_backfill.sh 的硬编码集合形成两份副本、改一处漏一处（§22 登记点一致性）。
MARGIN_FUNC_PREFIX = "stock_margin"

# 不参与内容比对的顶层字段（否则每次采集/每个时段都会误判成「内容变化」）：
#   collected_at   ← collect_log.run_at / intraday snapshot 时间（采集时间，非数据）
#   collect_health ← collect_log 最新 warn/error 记录（采集过程状态，非数据）
#   signals_meta   ← _hm 墙钟分段（a-share-close / full / evening）与 generated_at
#   _fx_activation ← export.write_json 给受管 JSON 统一注入的 FX 激活标记（读 env，非 DB 派生；
#                    磁盘产物有、DB 现算载荷没有，不剔除会恒判「内容不同」）
# 数据面（date / scores / today / *_6m / signals_today / indices_sparkline …）全部保留。
VOLATILE_KEYS = ("collected_at", "collect_health", "signals_meta", "_fx_activation")


def normalize(obj):
    """去掉易变字段后的可比对视图（顶层浅剔除；overview 的易变字段都在顶层）。"""
    if not isinstance(obj, dict):
        return obj
    return {k: v for k, v in obj.items() if k not in VOLATILE_KEYS}


def compare_artifact(payload: dict, data_dir: Path) -> tuple[bool, str]:
    """比对「DB 现算 overview 载荷」与「磁盘已生成 overview.json」（剔除易变字段后）。"""
    path = Path(data_dir) / "overview.json"
    if "overview.json" not in payload:
        return False, "载荷缺失"
    if not path.exists():
        return False, "产物不存在"
    try:
        disk = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - 坏文件按需部署，不阻塞链路
        return False, f"读取/解析失败: {exc}"
    same = digest(normalize(payload["overview.json"])) == digest(normalize(disk))
    return same, "一致" if same else "内容不同"


def compare_series(payload: dict, data_dir: Path) -> tuple[bool, str]:
    """比对「DB 现算受管指标日序列」与「磁盘 a-stock-all.json 中同指标 data」逐位一致。

    序列由 export 的 queries.a_stock(range_for("all")) 写入 a-stock-*.json，前端
    「大盘→A股」龙虎榜/资金面分组图直接渲染；overview 只带 KPI 当日值，不承载序列。
    all 是各短区间的超集：all 一致 ⇒ 3m/6m/1y/3y/5y 的同指标切片也一致。
    直接比较序列对象（与 export 同源的 queries.metric_series 产物），不另写哈希实现。
    """
    path = Path(data_dir) / "a-stock-all.json"
    if "a-stock-all.json" not in payload:
        return False, "载荷缺失"
    if not path.exists():
        return False, "产物不存在"
    try:
        disk = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - 坏文件按需部署，不阻塞链路
        return False, f"读取/解析失败: {exc}"
    disk_metrics = disk.get("metrics") or {}
    guarded = payload["a-stock-all.json"].get("metrics") or {}
    diffs = [
        mid for mid, entry in guarded.items()
        if (disk_metrics.get(mid) or {}).get("data") != entry.get("data")
    ]
    if diffs:
        return False, "以下指标序列与已生成产物不一致: " + ", ".join(diffs)
    return True, f"{len(guarded)} 条受管指标序列一致"


def decide(payload: dict, data_dir: Path, state_file: Path) -> tuple[bool, list[str]]:
    """汇总判定。返回 (是否需要 deploy, 证据行列表)。纯函数，供单测直接调用。"""
    lines: list[str] = []
    content_same, detail = compare_artifact(payload, data_dir)
    lines.append(f"[overview.json] {'✓' if content_same else '✗'} {detail}")

    series_same, series_detail = compare_series(payload, data_dir)
    lines.append(f"[a-stock-all.json] {'✓' if series_same else '✗'} {series_detail}")

    deployed_ok, deployed_detail = deployed_after_write(state_file, data_dir, ARTIFACTS)
    lines.append(f"[deploy-state] {'✓' if deployed_ok else '✗'} {deployed_detail}")

    if content_same and series_same and deployed_ok:
        return False, lines
    return True, lines


def guarded_metric_ids(cfg) -> list[str]:
    """本守卫必须比对的指标：group=lhb（龙虎榜）+ func 为两市融资余额的指标（两融）。

    从 config 动态派生（不硬编码 id）：新增 lhb 指标或换融资源函数时自动纳入，
    避免「新指标写进 a-stock 但守卫看不到」的漏判（§22 登记点一致性）。
    """
    ids: list[str] = []
    for m in cfg.get("metrics", []):
        if not m.get("enabled"):
            continue
        func = m.get("func") or ""
        if m.get("group") == "lhb" or func.startswith(MARGIN_FUNC_PREFIX):
            ids.append(m["id"])
    return list(dict.fromkeys(ids))


def payloads_from_db() -> dict:
    """现算比对载荷（与 deploy 时 export 同一套查询函数，只读无副作用）：

    - overview.json：queries.overview（KPI / sparkline / 情绪分）
    - a-stock-all.json：受管指标的全历史日序列（queries.metric_series + range_for("all")），
      与 export_a_stock 同源；各短区间是其切片，故只需比对 all。
    """
    code_root = Path(__file__).resolve().parent.parent
    for p in (str(code_root), str(code_root / "scripts")):
        if p not in sys.path:
            sys.path.insert(0, p)
    from app import queries  # 延迟导入：纯函数单测不拉 app 依赖
    from app.collector.fetchers import load_config
    from app.db import get_conn

    cfg = load_config()
    conn = get_conn()
    try:
        start, end = queries.range_for("all")
        series = {mid: queries.metric_series(conn, mid, start, end)
                  for mid in guarded_metric_ids(cfg)}
        return {
            "overview.json": queries.overview(conn, cfg),
            "a-stock-all.json": {"metrics": {mid: {"data": data} for mid, data in series.items()}},
        }
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    default_data_dir = None
    default_state_file = None
    try:  # 默认随数据根派生（env REPO → 布局），导入失败则要求显式传参
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from pick_repo import data_root  # noqa: E402
        root = data_root()
        default_data_dir = root / "static-site" / "data"
        default_state_file = root / "data" / "deploy_fail_state.json"
    except Exception:  # noqa: BLE001
        pass

    ap = argparse.ArgumentParser(description="龙虎榜/两融兜底轮是否需要重新 deploy（0=跳过 / 1=部署）")
    ap.add_argument("--chain", choices=("lhb", "rzhb"), default="lhb",
                    help="链名（只影响日志前缀）")
    ap.add_argument("--data-dir", default=str(default_data_dir) if default_data_dir else None,
                    help="static-site/data 目录（默认随数据根派生）")
    ap.add_argument("--state-file", default=str(default_state_file) if default_state_file else None,
                    help="deploy_fail_state.json 路径（默认随数据根派生）")
    args = ap.parse_args(argv)
    tag = f"[{args.chain}-deploy-guard]"
    if not args.data_dir or not args.state_file:
        print(f"{tag} 无法派生默认路径，请显式传 --data-dir/--state-file", file=sys.stderr)
        return 1

    data_dir = Path(args.data_dir)
    state_file = Path(args.state_file)

    try:
        payload = payloads_from_db()
    except Exception as exc:  # noqa: BLE001 - 算不出载荷就按需要部署（fail-safe）
        print(f"{tag} 计算 DB overview 载荷失败({exc}) → 按需要 deploy", file=sys.stderr)
        return 1

    need_deploy, lines = decide(payload, data_dir, state_file)
    for line in lines:
        print(f"{tag} {line}")
    if need_deploy:
        print(f"{tag} 结论: 需要 deploy（内容有变化或未确认已上线）")
        return 1
    print(f"{tag} 结论: 已上线产物与当前 DB 一致且已成功部署 → 跳过重复 deploy")
    return 0


if __name__ == "__main__":
    sys.exit(main())