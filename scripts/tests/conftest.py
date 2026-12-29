# -*- coding: utf-8 -*-
"""scripts/tests 共享 pytest 环境(2026-10-03 新增, CI 门禁 ⑧ pytest 加固)。

背景: scripts/tests 由「脚本式自测」改造为真 pytest(CI Quality Gate ⑧ 收集崩溃修复),
本 conftest 统一解决三个环境问题, 所有 test_*.py 共享(不用每个文件重复 sys.path 样板)。

① sys.path: 仓库根 + scripts/ 入 path。test 文件 import notify / alert_denoise_rules /
   retry_failed_metrics / backfill_direct_metrics 等 scripts/ 目录模块需要。
   pytest 默认只把 test 文件所在目录(scripts/tests)加入 sys.path(import-mode=prepend),
   不包含 scripts/, 故必须显式注入(与既有三个正常测试 test_kelly_stats 等做法一致)。

② REPO env: backfill_direct_metrics.py 顶层 `os.environ.get("REPO", 开发者主仓绝对路径缺省)`
   的缺省值是开发者主仓绝对路径, CI(ubuntu runner)上不存在 → 显式 setdefault 为仓库根,
   消除主仓绝对路径依赖(且测试文件不再硬编码任何绝对路径)。

③ 第三方库 stub(CI 依赖最小化): CI ⑧ 装 pytest + pyyaml + numpy/pandas/pyarrow
   (#213 方案 A2, 2026-10-07 起; 版本 pin 与依据见
   docs/ops/213-batch2-dependency-decision-20261007.md), 而 retry_failed_metrics /
   backfill_direct_metrics 会 import app.collector 生产链
   (fetchers → multisource/fapi_fallback/fapi_daily, base), 其顶层 `import requests /
   pandas / akshare / pyarrow`。其中 numpy/pandas/pyarrow 已随 ⑧ 装上(CI find_spec
   命中 → 不 stub); 仅 requests / akshare 仍走 stub(网络采集层: 装齐会拖慢门禁且含
   网络/DNS 依赖, 不适合 CI 常驻; akshare 边界判据见上述决策报告 §1)。因测试只
   「import 模块 + 调纯函数/方向patch」、从不调用第三方库方法, 只需保证这些 import
   语句能解析 → 对「未安装」的库注入空 ModuleType stub。本地 venv 已装有真实库时
   find_spec 命中 → 不 stub, 保持与生产同构(原脚本式自测的行为不变)。
   - requests: app/collector/base.py 顶层 `EM_SESSION = requests.Session()` 后紧跟
     `EM_SESSION.headers.update(...)`, stub 的 Session 需带可 update 的 headers dict +
     mount() 空实现(运行时 .get 等不在 stub → AttributeError 响亮失败, 不假绿)。
   - pandas / akshare: 仅顶层 import, 无子模块访问。
   - pyarrow: fapi_daily.py 顶层 `import pyarrow.parquet as pq`, 需连子模块一起 stub
     (空模块无 __path__, 单独 stub 父包会导致 `import pyarrow.parquet` 从磁盘找不
     到子模块而 ImportError)。

注: base.py 顶层 `_SWS_IP = _resolve_sws_ip()` 会做一次真实 DNS 解析, 内层 try/except
兜底(fallback 固定 IP), CI/本地均不抛; baostock_socket_timeout 的 apply_socket_timeout()
内置 try import baostock, CI 无 baostock 时静默跳过。均已实测。切勿为省事删除 stub, 否则
rfm/bdm 两个测试在 CI 上会退回 ImportError。
"""
import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).absolute().parent.parent.parent  # scripts/tests -> 仓库根
SCRIPTS = ROOT / "scripts"

for _p in (str(SCRIPTS), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault("REPO", str(ROOT))

# F7(2026-11-30 审查/L48): 全量测试默认关死生产告警状态写入与恢复外发。
# 不设时, 生产者脚本/notify 在带真实配置的树里可能写真实 data/alerts 状态甚至 fail-open 发送。
# 需要测真实机制的用例自行 monkeypatch.delenv 打开(本仓 test_alert_batch1 即如此)。
os.environ.setdefault("ALERT_EPISODE_DISABLE", "1")
os.environ.setdefault("FE_ERR_GUARD_DISABLE", "1")
# #462(2026-12-29, L48): upload_r2.py __main__ 挂了 atexit 的「R2 写入重试轮级汇总」
# 通知 —— 测试会话(含其派生子进程, env 继承)必须默认关死该真实发送链路; 需要测汇总机制
# 的用例(test_462)自行 monkeypatch.delenv 打开后用 notify 打桩验证。
os.environ.setdefault("R2_RETRY_SUMMARY_DISABLE", "1")

# ③ 未安装的第三方库注入 stub(本地已装则保持真库)。
#   实现已抽到 scripts/tests/_ci_stubs.py(**单一事实源**,2026-10-09 CI #727 红修复):
#   pytest 进程内由本 conftest 调用;**裸子进程**里 import app.collector 生产链的脚本
#   (gen_fapi_golden_238.py 的 oracle 子进程 / fapi_oom_mem_probe.py)不加载 conftest,
#   须各自调用**同一函数**, 否则在 CI(缺 requests, 见 ci.yml `pip install` 行)上
#   ModuleNotFoundError ⇒ 门禁 ⑧ 红。判据/边界见该模块 docstring。
if str(Path(__file__).parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).parent))  # 同目录, 便于 import _ci_stubs
from _ci_stubs import install_missing_third_party_stubs  # noqa: E402

install_missing_third_party_stubs()

# ④ upload_r2 顶层 load_env() 垫片(2026-10-06, CI 门禁 ⑧ 收集期崩溃根治, 原 #219 事故)
#   scripts/upload_r2.py 模块级 `load_env()`(:269) 若无 .env 会 `sys.exit`(:251), 其后
#   `os.environ["R2_BUCKET"]` 等再硬取(:270-275)。CI(ubuntu runner)无 .env(`.gitignore` 忽略)
#   ⇒ 任何测试文件顶层 `import upload_r2` 会在 **pytest 收集期**触发 SystemExit ⇒ INTERNALERROR
#   「no tests ran」(exit 3) ⇒ 整个 Job1 ⑧ 全军覆没(**不是**只挂一个文件; 收集期崩会让本目录
#   全部用例一条都不跑)。
#   本垫片在 conftest 加载期(早于 pytest 收集任何 test 模块)铺一个临时 .env:
#     ① `GIT_REPO` 指向 tempdir(命中 _find_env() 的 `$GIT_REPO/.env` 候选);
#     ② tempdir 内 `.env` 含 4 个键, 满足「文件存在 + 顶层 os.environ[...] 键齐」两道校验。
#   值全 dummy。垫片**只决定「模块能否 import」, 不产生任何真实触达**: 引用 upload_r2 的两个
#   测试(test_193 / test_219)对其调用全是纯函数 / 临时树输入; test_193 的自验脚本还对上传播径
#   与 notify 逐条打桩(见其 docstring「零外发自证」, 遵循 §18 L48)。setdefault 不覆盖已设值
#   (本机开发环境已 export GIT_REPO 时不改动), 只补 CI 的缺口。
#   注: 与 test_193 原先内联的同类垫片合并为本处单一事实源(§5.1 消除重复), 两文件共用。
_ENV_SHIM_DIR = Path(tempfile.mkdtemp(prefix="ci-env-shim-"))
(_ENV_SHIM_DIR / ".env").write_text(
    "R2_BUCKET=ci-shim-test\n"
    "R2_S3_ENDPOINT=https://invalid.example\n"
    "R2_S3_ACCESS_KEY_ID=ci-shim\n"
    "R2_S3_SECRET_ACCESS_KEY=ci-shim\n",
    encoding="utf-8",
)
os.environ.setdefault("GIT_REPO", str(_ENV_SHIM_DIR))

# #226(2026-10-11): 垫片 tempdir 显式清理。此前 `mkdtemp(prefix="ci-env-shim-")` 从不回收
#   ⇒ 本机每跑一次 pytest 就在 /tmp 留一个 `ci-env-shim-*` 目录(CI 一次性 runner 无害,
#   但本机长期累积)。用 atexit 注册进程退出时删除(ignore_errors=True: 已删/占用时不抛,
#   清理失败不影响测试结论)。仅在**本进程创建**垫片时注册(setdefault 命中已设 GIT_REPO 的
#   分支同样注册, 因其 mkdtemp 已执行)——atexit 保证 pytest 正常退出必回收。
atexit.register(shutil.rmtree, _ENV_SHIM_DIR, ignore_errors=True)


# 注册自定义 mark(避免 PytestUnknownMarkWarning; #333 批1 collect_fof_nav 用)
def pytest_configure(config):
    config.addinivalue_line("markers", "network: 需真实外网(CI 默认跳过, 本机 -m network 手动跑)")


# F2/ISSUE-1: network 标记的用例默认 skip(防 CI 全量 pytest 实跑东财 API 非确定性)。
#   仅当①显式 `-m network` 或②环境变量 COLLECT_NETWORK_TESTS=1 开启时才实跑。
#   CI 全量 pytest 走默认路径 ⇒ 收集到 network 用例自动 skip(CI 路径不跑网络)。
def pytest_collection_modifyitems(config, items):
    import pytest  # 局部 import, conftest 顶层已有 pytest 依赖(测试文件都 import)
    markexpr = getattr(config.option, "markexpr", "") or ""
    if markexpr and "network" in markexpr:
        return  # 显式 -m network ⇒ 跑 network 用例, 不 skip
    if os.environ.get("COLLECT_NETWORK_TESTS") == "1":
        return  # 环境变量显式开启 ⇒ 跑, 不 skip
    skip_net = pytest.mark.skip(reason="network 用例: CI 默认跳过(-m network 或 COLLECT_NETWORK_TESTS=1 手动跑)")
    for it in items:
        if "network" in {m.name for m in it.iter_markers()}:
            it.add_marker(skip_net)