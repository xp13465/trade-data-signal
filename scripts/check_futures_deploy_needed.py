#!/usr/bin/env python3
"""check_futures_deploy_needed.py — 期货兜底轮是否还需要重新 deploy（2026-12-03）

【为什么需要它（P1，12-02 21:34 兜底轮阻断）】
  12-02 19:45 主跑已成功采到并部署当日期货数据；21:20 兜底轮再次采到**同一批数据**，
  却照原逻辑**无条件重跑 deploy**（全量重算 index + 全站 export），运行期与
  turnover（21:25 写 boot/overview）、fund_nav 自愈（21:27-21:32）并发写同一批
  static-site/data 产物 ⇒ 首轮校验 1450 对一致、8 分钟后复检报
  `track_score_map_vs_index 1364 对不一致`，deploy 中止（真阻断，非数据错）。
  根因取证：docs/ops/futures-fallback-skip-deploy-20261203.md（研究文档 §2）。

【判据：两条同时成立才跳过重复 deploy（缺一即按原逻辑 deploy，fail-safe）】
  A. 内容没变：本次采集后 DB 的期货导出载荷（futures.json / futures_acc_trend.json /
     futures_acc_conclusion.json 三件，用 export.py 同一套函数现算、规范化 JSON 后
     SHA-256 比对）与 $REPO/static-site/data/ 上已生成的产物**逐字段一致**。
  B. 已成功部署：$REPO/data/deploy_fail_state.json 的 `last_success_at` **不早于**
     三件产物的最大 mtime —— 即「磁盘上这版产物本身已经随一次成功的 deploy 上线」。
     只做 A 不够：若上一轮 export 写完文件但 git push 失败，A 也会成立（文件被改写但
     没上线），此时必须重跑 deploy；B 用 deploy 成功时间戳堵住这个洞。

【退出码】0 = 无需 deploy（跳过） / 1 = 需要 deploy（有变化 / 产物缺失 / 状态缺失 /
  载荷计算失败，一律按需部署）。

【自测】scripts/tests/test_futures_fallback_skip_deploy_20261203.py（纯函数 + 临时库/临时目录）。

【用法】
  python scripts/check_futures_deploy_needed.py \
      --data-dir "$REPO/static-site/data" --state-file "$REPO/data/deploy_fail_state.json"
  （两个参数都可省略：默认随 pick_repo.data_root() 派生）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime
from pathlib import Path

ARTIFACTS = ("futures.json", "futures_acc_trend.json", "futures_acc_conclusion.json")
SUCCESS_TS_FMT = "%Y-%m-%d %H:%M:%S"


def canonical_json(obj) -> str:
    """规范化序列化：键排序 + 紧凑分隔符 ⇒ 同一内容必得同一串（与写盘格式无关）。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)


def digest(obj) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def compare_artifacts(payloads: dict, data_dir: Path) -> list[tuple[str, bool, str]]:
    """逐件比对「DB 现算载荷」与「磁盘已生成产物」。

    返回 [(文件名, 是否一致, 说明)]。产物不存在/解析失败 = 不一致（按需部署）。
    """
    results: list[tuple[str, bool, str]] = []
    for name in ARTIFACTS:
        path = Path(data_dir) / name
        if name not in payloads:
            results.append((name, False, "载荷缺失"))
            continue
        if not path.exists():
            results.append((name, False, "产物不存在"))
            continue
        try:
            disk = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 - 坏文件按需部署，不阻塞链路
            results.append((name, False, f"读取/解析失败: {exc}"))
            continue
        same = digest(payloads[name]) == digest(disk)
        results.append((name, same, "一致" if same else "内容不同"))
    return results


def deployed_after_write(state_file: Path, data_dir: Path,
                         artifacts=ARTIFACTS) -> tuple[bool, str]:
    """B 判据：磁盘产物是否已随一次成功 deploy 上线。

    last_success_at（deploy 段2 成功收尾时写入）不早于三件产物最大 mtime
    ⇒ 这版文件已在上线范围内。状态缺失/损坏/时间格式不认识一律判 False（按需部署）。

    `artifacts` 可传（2026-12-03 推广 lhb/rzhb 守卫时复用本函数，传自己的产物清单）；
    默认值 = 期货三件，行为与引入参数前逐位一致。
    """
    state_path = Path(state_file)
    if not state_path.exists():
        return False, f"部署状态文件不存在: {state_path}"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        ts = str(state.get("last_success_at") or "").strip()
        last_success = datetime.strptime(ts, SUCCESS_TS_FMT)
    except Exception as exc:  # noqa: BLE001
        return False, f"部署状态不可用: {exc}"
    mtimes = []
    for name in artifacts:
        path = Path(data_dir) / name
        if not path.exists():
            return False, f"产物不存在，无法判断上线状态: {path}"
        # 截到秒：last_success_at 是秒级字符串，文件 mtime 带微秒 ⇒ 同秒内成功也算已上线
        mtimes.append(datetime.fromtimestamp(int(path.stat().st_mtime)))
    newest = max(mtimes)
    if last_success < newest:
        return False, (f"产物晚于最近一次成功 deploy（产物 mtime {newest} > "
                       f"last_success_at {last_success}），可能未上线")
    return True, f"last_success_at {last_success} >= 产物 mtime {newest}"


def decide(payloads: dict, data_dir: Path, state_file: Path) -> tuple[bool, list[str]]:
    """汇总判定。返回 (是否需要 deploy, 证据行列表)。纯函数，供单测直接调用。"""
    lines: list[str] = []
    compared = compare_artifacts(payloads, data_dir)
    for name, same, detail in compared:
        lines.append(f"[{name}] {'✓' if same else '✗'} {detail}")
    content_same = all(same for _, same, _ in compared)

    deployed_ok, deployed_detail = deployed_after_write(state_file, data_dir)
    lines.append(f"[deploy-state] {'✓' if deployed_ok else '✗'} {deployed_detail}")

    if content_same and deployed_ok:
        return False, lines
    return True, lines


def _load_export_module(repo_root: Path):
    """按路径加载 static-site/export.py（复用 export_futures_acc_trend/conclusion，
    避免把导出结构复刻成第二份实现，§5.4⑦ 同构对账风险）。"""
    import importlib.util

    path = repo_root / "static-site" / "export.py"
    spec = importlib.util.spec_from_file_location("_futures_export_probe", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 export.py: {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def invoked_code_root(script_file: str) -> Path:
    """repo 根定位：**不折叠 symlink**（2026-12-08 修复 sys.path 穿透缺陷）。

    缺陷（云上 12-04 起实测）：旧版 `Path(__file__).resolve().parent.parent` 把
    `<REPO>/scripts` symlink（云 trade-data/scripts -> trade-data-signal/scripts）折叠成
    signal 树本体插进 sys.path 最前 → `from app import queries` 命中 signal 树 →
    `app/collector/etf_national_team.py` 的 DB_PATH（`__file__` 派生，不折叠）落
    signal/data/ 空壳库（两表皆无）→ queries.overview() no such table。
    本函数与 export.py:38-44 / export_etf_hist.py:54-64 同口径：用**字面路径**
    （absolute，不折叠 symlink）派生 repo 根——经 `<REPO>/scripts` symlink 调用时返回
    `$REPO` 本体，app 包经 `$REPO/app` symlink 加载，`__file__` 派生的 DB_PATH 落
    `$REPO/data` 主库。（与 pick_repo.invoked_root 同语义；本守卫为读侧，--data-dir
    默认值另由 pick_repo.data_root() 负责，不在此处混用。）

    结构断言（不得静默跑空库）：定位出的 repo 根必须是有效代码树（app/queries.py 在位），
    否则 SystemExit 响亮失败——定位异常宁可退出，绝不带错树继续。
    """
    root = Path(script_file).absolute().parent.parent
    if not (root / "app" / "queries.py").is_file():
        raise SystemExit(
            f"[deploy-guard] repo 根定位异常: {root} 缺 app/queries.py"
            f"（调用文件 {script_file}；疑似 symlink 折叠/错树/残缺 checkout），"
            "拒绝继续（不静默跑空库）")
    return root


def assert_app_from_code_root(app_module, code_root: Path) -> None:
    """防御断言：`app` 包必须真的从 code_root 加载（而非 sys.path 残留的其他树）。

    传 app 包本身或其直属子模块（app/queries.py 级；`.parent` 即 app 包目录）。
    场景：同进程此前 import 过另一棵树的 app（sys.modules 缓存），`from app import
    queries` 会复用缓存 → `__file__` 派生的 DB_PATH 落另一棵树（空壳库）。发现即
    SystemExit 响亮失败，不静默跑空库。
    """
    app_dir = Path(app_module.__file__).absolute().parent
    if app_dir != code_root / "app":
        raise SystemExit(
            f"[deploy-guard] app 包加载树异常: 实际 {app_dir} ≠ 预期 {code_root / 'app'}"
            "（sys.path/sys.modules 残留其他树的 app？），拒绝继续（不静默跑空库）")


def payloads_from_db() -> dict:
    """现算三件期货产物的 DB 载荷（与 deploy 时 export 同一套函数，不含写盘/写库副作用）。

    注意：故意不调 export.export_futures（它有 record_ih_detail_acc 写库 hook），
    只调它内部同源的 queries.futures_data —— 产物内容逐字段相同，但不写 DB。
    """
    # 不用 resolve()（2026-12-08 修复）：折叠 symlink 会把 signal 树本体插进 sys.path
    # 最前，app 命中 signal 树 → __file__ 派生的 DB_PATH 落空壳库（见 invoked_code_root）
    code_root = invoked_code_root(__file__)
    for p in (str(code_root), str(code_root / "scripts")):
        if p not in sys.path:
            sys.path.insert(0, p)
    from app import queries  # 延迟导入：纯函数单测不拉 app 依赖
    from app.db import get_conn
    assert_app_from_code_root(queries, code_root)

    exporter = _load_export_module(code_root)
    conn = get_conn()
    try:
        return {
            "futures.json": queries.futures_data(conn),
            "futures_acc_trend.json": exporter.export_futures_acc_trend(conn),
            "futures_acc_conclusion.json": exporter.export_futures_acc_conclusion(conn),
        }
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    default_data_dir = None
    default_state_file = None
    try:  # 默认随数据根派生（env REPO → 布局），导入失败则要求显式传参
        # absolute 不折叠 symlink（2026-12-08）：折叠会把 pick_repo 挂到 symlink 指向的
        # signal 树解析（INVOKED_ROOT 失真），见 payloads_from_db 同款注释
        sys.path.insert(0, str(Path(__file__).absolute().parent))
        from pick_repo import data_root  # noqa: E402
        root = data_root()
        default_data_dir = root / "static-site" / "data"
        default_state_file = root / "data" / "deploy_fail_state.json"
    except Exception:  # noqa: BLE001
        pass

    ap = argparse.ArgumentParser(description="期货兜底轮是否需要重新 deploy（0=跳过 / 1=部署）")
    ap.add_argument("--data-dir", default=str(default_data_dir) if default_data_dir else None,
                    help="static-site/data 目录（默认随数据根派生）")
    ap.add_argument("--state-file", default=str(default_state_file) if default_state_file else None,
                    help="deploy_fail_state.json 路径（默认随数据根派生）")
    args = ap.parse_args(argv)
    if not args.data_dir or not args.state_file:
        print("[futures-deploy-guard] 无法派生默认路径，请显式传 --data-dir/--state-file",
              file=sys.stderr)
        return 1

    data_dir = Path(args.data_dir)
    state_file = Path(args.state_file)

    try:
        payloads = payloads_from_db()
    except Exception as exc:  # noqa: BLE001 - 算不出载荷就按需要部署（fail-safe）
        print(f"[futures-deploy-guard] 计算 DB 期货载荷失败({exc}) → 按需要 deploy", file=sys.stderr)
        return 1

    need_deploy, lines = decide(payloads, data_dir, state_file)
    for line in lines:
        print(f"[futures-deploy-guard] {line}")
    if need_deploy:
        print("[futures-deploy-guard] 结论: 需要 deploy（内容有变化或未确认已上线）")
        return 1
    print("[futures-deploy-guard] 结论: 已上线产物与当前 DB 一致且已成功部署 → 跳过重复 deploy")
    return 0


if __name__ == "__main__":
    sys.exit(main())