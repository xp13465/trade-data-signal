#!/usr/bin/env python3
"""fapi_bj_width_export.py — 北交所宽度产物最小 export + R2 上传(#101 F4 时序修复, 2026-09-06)。

背景: FAPI 日线 18:10 采集(fapi_daily_syn.sh)完成后, 北交所宽度 a_bj_* 当天数据已入 daily_metric;
     但 17:50 update_all 宽度 pipeline 用的还是昨日 FAPI 数据(采集时点晚于它), 北交所宽度卡因此差一天。
     F4 拍板: 链式里补一步 export, 当天数据 18:10 采完即上 R2, 当天可见(不等次日 17:50)。

产物(最小范围: 只重导北交所宽度相关, 不重算无关产物, 不与 17:50 既有产物互扰):
  - data/overview.json                     北交所宽度卡当前值(today.metrics.a_bj_*) + a_bj_*_6m sparkline
  - data/a-stock-{3m,6m,1y,3y,5y,all}.json 历史走势(metrics.a_bj_width_*, 前端 KPI 详情弹窗 range)
  - data/boot.json + signals_today.json     overview 的首屏派生副本，必须同批刷新和发布

通道(复用既有, 不新造):
  - export: 复用 static-site/export.py 的 export_overview/export_a_stock/write_json(与 deploy.sh 同源查询逻辑)
  - R2: 复用 scripts/upload_r2.py 的 upload-data-files 命令 —— 精准传指定文件到 R2 data/ 前缀 +
        自动 purge CF edge cache(static-site/data/ 已整体 gitignore 移出 git, 线上主站/备站
        /data/ rewrite 与 R2 大range直链均读 R2; 18:10 时点内不做 git push, §14 该时点无 deploy,
        R2 上传即完成数据上线)。

失败语义: 与 bj_width 同(新增指标缺供不影响既有功能)—— 产物生成任一步失败仅打印告警,
    不上传 R2(防旧产物覆盖), exit 1 让链式 wrapper 的 || 兜底 WARN 不阻断。

CLI:
  python scripts/fapi_bj_width_export.py           # 导出 + 上传 R2(链式调用)
  python scripts/fapi_bj_width_export.py --no-upload  # 只导出不上传(本地自测/排查)

依赖:
  REPO env(未设时委托 pick_repo.data_root() 按布局推导数据根,#384 批4)决定读主库 DB 与
  写 static-site/data 的位置。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

try:  # R2 等锁超时诊断(2026-10-23 同类面): 只读 lsof + 子进程输出尾段。
    # A 方案后上传可能走全局锁或小锁 ⇒ 逐把探测(probe_locks + lock_paths_from_env)。
    # 辅助模块缺失/异常不得影响上传主流程(fail-safe): 退化为空串。
    from r2_lock_probe import lock_paths_from_env, probe_locks, subprocess_output_tail  # noqa: E402
except Exception:  # noqa: BLE001
    def lock_paths_from_env(include_domains=False):  # noqa: D401
        return []

    def probe_locks(_paths):  # noqa: D401
        return ""

    def subprocess_output_tail(_exc, limit=2000):  # noqa: D401
        return ""

from pick_repo import data_root  # noqa: E402  (#384 批4: 数据根唯一权威入口)
from fx_contract_assert import first_screen_contract  # noqa: E402  (首屏契约含 _fx_activation 兼容)

REPO = Path(os.environ.get("REPO") or data_root())  # 数据根(#384 批4): 禁止写死机器路径
PY = REPO / ".venv" / "bin" / "python"

# ── 复用 static-site/export.py(与 deploy.sh 同源查询逻辑)───────────────────────
# 必须经 trade-data 路径 import(不 resolve symlink), 使 export.ROOT=trade-data →
# app.db.DB_PATH=trade-data/data/sentiment.db 主库(§9 cwd trade-data 方案, 防读滞后镜像)。
sys.path.insert(0, str(REPO / "static-site"))
sys.path.insert(0, str(REPO))
import export as exp  # noqa: E402


def _export_products(conn, cfg) -> bool:
    """只重导出北交所宽度相关产物。任一步失败返回 False(整体不上传)。"""
    ok = True
    # 1) overview.json(北交所宽度卡当前值 + a_bj_*_6m sparkline)
    try:
        exp.write_json(exp.DATA_DIR / "overview.json", exp.export_overview(conn, cfg))
        print(f"  ✓ overview.json", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"  ✗ overview.json 导出失败: {e}", flush=True)
        ok = False
    # 2) a-stock-{3m,6m,1y,3y,5y,all}.json(北交所宽度历史走势, 前端 range 弹窗)
    for rng in exp.EXPORT_RANGES:
        fname = f"a-stock-{rng}.json"
        try:
            exp.write_json(exp.DATA_DIR / fname, exp.export_a_stock(conn, cfg, rng))
            print(f"  ✓ {fname}", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"  ✗ {fname} 导出失败: {e}", flush=True)
            ok = False
    if ok:
        try:
            exp.export_boot()
            overview = json.loads((exp.DATA_DIR / "overview.json").read_text())
            boot = json.loads((exp.DATA_DIR / "boot.json").read_text())
            signals = json.loads((exp.DATA_DIR / "signals_today.json").read_text())
            # 三键相等 + `_fx_activation` 两侧一致(仅一侧有=旧产物过渡期兼容); 不删 marker。
            contract_ok, contract_why = first_screen_contract(
                overview, boot.get("overview"), signals)
            if not contract_ok:
                raise ValueError(f"overview/boot/signals_today 合同不一致: {contract_why}")
            print("  ✓ boot.json + signals_today.json 首屏合同一致", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"  ✗ 首屏派生刷新/合同校验失败: {e}", flush=True)
            ok = False
    return ok


# ── R2 上传外层超时 + 倒置守卫(#223, 对齐 #217② 先例)────────────────────────
# 三层梯度:
#   内层 = R2 单请求 HTTP 超时 R2_UPLOAD_HTTP_TIMEOUT(本机默认 30, 云上 .env = 600)
#   本层 = 对 upload_r2.py 的 subprocess 超时(下 _R2_UPLOAD_TIMEOUT)
#   外层 = systemd TimeoutStartSec(trade-fapi-daily.service = **0 无限**, 无上限 ⇒ 本层即唯一墙钟)
# 判据: 本层 ≤ 内层 = 梯度倒置/零梯度 ⇒ 内层仍在合法重试时本层已杀子进程, 丢了子进程自身的
#      诊断输出与「--skip-if-locked 等锁重试」窗口。故本层取 内层 600 + 300 余量 = 900。
_R2_UPLOAD_TIMEOUT = 900
_R2_UPLOAD_TIMEOUT_MARGIN = 300


def _r2_upload_timeout() -> int:
    """本层 subprocess 超时;若与内层 R2 HTTP 超时构成倒置/零梯度 ⇒ 自动抬升 + 告警。"""
    try:
        http_to = int(os.environ.get("R2_UPLOAD_HTTP_TIMEOUT") or "30")
    except ValueError:
        http_to = 30
    if _R2_UPLOAD_TIMEOUT <= http_to:
        want = http_to + _R2_UPLOAD_TIMEOUT_MARGIN
        print(f"⚠ [fapi-bj-width-export] 外层 R2 上传超时 {_R2_UPLOAD_TIMEOUT}s <= 内层 HTTP 超时 "
              f"{http_to}s(梯度倒置/零梯度), 自动抬升到 {want}s(内层+{_R2_UPLOAD_TIMEOUT_MARGIN}s 余量)",
              flush=True)
        return want
    return _R2_UPLOAD_TIMEOUT


def _upload_r2(files) -> bool:
    """复用 upload_r2.py upload-data-files 精准上传 R2 data/ 前缀(自动 purge edge cache)。"""
    cmd = [str(PY), str(REPO / "scripts" / "upload_r2.py"), "upload-data-files", *files]
    env = {**os.environ, "REPO": str(REPO)}
    # 2026-10-28 分域+梯度: 顶层 data/*.json 域; 锁等待 600s < 本层 subprocess timeout 900s。
    env["R2_UPLOAD_LOCK_DOMAIN"] = "data"
    env["R2_UPLOAD_LOCK_TIMEOUT"] = "600"
    _to = _r2_upload_timeout()
    try:
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=_to)
        sys.stdout.write(r.stdout)
        sys.stderr.write(r.stderr)
        if r.returncode != 0:
            print(f"  ✗ upload-data-files 退出码 {r.returncode}", flush=True)
            return False
        return True
    except subprocess.TimeoutExpired as e:
        # 2026-10-23 同类面(与 nextday_plan_generator C 方案同病灶): capture_output=True 吞掉
        # 子进程 stderr 的等锁心跳, 日志里只剩「超时(Ns)」看不出在等锁。补 stderr 尾段 + 只读
        # 持锁候选; **不改 timeout(见 _r2_upload_timeout)、不改降级行为(仍 return False)**。
        _tail = subprocess_output_tail(e)
        _holder = probe_locks(lock_paths_from_env(include_domains=True))
        print(f"  ✗ upload-data-files 超时({_to}s)", flush=True)
        print(f"    子进程输出尾段(等锁心跳): {_tail or '(空)'}", flush=True)
        print(f"    锁占用探测(lsof 只读, 全局锁/小锁逐把): "
              f"{_holder or '(探测不到, 可人工 lsof 排查)'}", flush=True)
        return False
    except Exception as e:  # noqa: BLE001
        print(f"  ✗ upload-data-files 异常: {e}", flush=True)
        return False


def _now() -> str:
    return dt.datetime.now().strftime("%F %T")


def main() -> int:
    no_upload = "--no-upload" in sys.argv
    files = ["overview.json", "boot.json", "signals_today.json"] + [f"a-stock-{rng}.json" for rng in exp.EXPORT_RANGES]
    print(f"=== [fapi-bj-width-export] {_now()} start (REPO={REPO}) ===", flush=True)

    cfg = exp.load_config()
    conn = exp.get_conn()

    if not _export_products(conn, cfg):
        print("[fapi-bj-width-export] ERROR: 产物导出失败, 不上传 R2(防旧产物覆盖)", flush=True)
        return 1

    if no_upload:
        print("[fapi-bj-width-export] --no-upload: 仅导出未上传(自测模式)", flush=True)
        return 0

    if not _upload_r2(files):
        print("[fapi-bj-width-export] ERROR: R2 上传失败(次日 17:50 runner 会重导重传)", flush=True)
        return 1

    print(f"=== [fapi-bj-width-export] {_now()} done (上传 {len(files)} 文件到 R2 data/) ===", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
