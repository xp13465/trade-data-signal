#!/usr/bin/env python3
"""#384 批2 app/db.py 阶梯收口契约 — 设计 §2.2 六场景 + 跨实现一致性(2026-11-29)。

设计权威: docs/ops/repo-unify-design-20261127.md §2.2。
改前病灶: 旧版用 `.absolute()` 视角的仓库根,在「经数据树(D)导入」与「经代码仓(C)导入」
两条路径下推出不同库位置(absolute vs resolve 分叉)。改后 app/db.py 不再自解析,
统一委托 scripts/pick_repo.py 的 code_root()/data_root()。

覆盖(对应设计表 6 场景):
  1. 经 D(候选 A:symlink 布局)导入 → D;
  2. 经 C 导入、mac 双仓(候选 B:兄弟 trade-data)→ D;
  3. 经 C 导入、单仓无 D → C;
  4. env REPO=C + 独立 D → SystemExit(与 pick_repo.data_root() 同一条错配都 raise);
  5. TRADE_SENTIMENT_DB 显式指定 → 用它 / 无效或 0 字节 → 报错(语义完全不变);
  6. monkeypatch DB_PATH → 尊重其值、不缓存(语义完全不变)。
外加: 跨实现一致性(同组 env/布局下 app.db 解析 == pick_repo.sentiment_db())、
「不是第二份实现」守卫(函数同一对象 + 源码不自解析 + DB_PATH 哨兵视角保留)、
两 PYTHONPATH 导入一致性。

零网络、全 tmp_path;**autouse fixture 打桩 `_alert_guard_blocked`(L48,绝不真发告警)**。
"""
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent   # scripts/tests -> 仓库根
SCRIPTS = REPO / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(REPO))

import pick_repo  # noqa: E402
from app import db as app_db  # noqa: E402


# ── 公共夹具 ────────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """清外部 env + 复位哨兵/缓存 + 打桩守卫告警(零外发)。"""
    for v in ("TRADE_SENTIMENT_DB", "REPO", "GIT_REPO", "MAIN_REPO"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(app_db, "_resolved_db_path", None)
    monkeypatch.setattr(app_db, "DB_PATH", app_db._DEFAULT_DB_PATH)
    monkeypatch.setattr(pick_repo, "_alert_guard_blocked", lambda m: None)
    yield


def _make_db(p: Path) -> Path:
    """造一个「存在且非空」的 sqlite 文件(0 字节会被 #335 判为缺库)。"""
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p)
    conn.execute("CREATE TABLE IF NOT EXISTS t (x INTEGER)")
    conn.commit()
    conn.close()
    return p


def _point_roots(monkeypatch, code: Path, invoked: Path) -> None:
    """把 pick_repo 的布局锚点指向本用例临时树(data_root() 按它们派生)。"""
    monkeypatch.setattr(pick_repo, "CODE_ROOT", code)
    monkeypatch.setattr(pick_repo, "INVOKED_ROOT", invoked)


def _mk_dual(tmp_path: Path, data_name: str = "trade-data") -> tuple[Path, Path]:
    """双树: C=.../trade + D=.../<data_name>(兄弟布局, 候选 B)。"""
    code = tmp_path / "code" / "trade"
    (code / "scripts").mkdir(parents=True)
    data = tmp_path / "code" / data_name
    data.mkdir()
    return code, data


# ── 场景 1~3:布局三形态 ─────────────────────────────────────────────────────────

def test_scenario1_import_via_data_tree(tmp_path, monkeypatch):
    """场景 1(经 D 导入, export.py 实跑路径):候选 A symlink 布局 → D, 逐字不变。"""
    code = tmp_path / "code" / "trade"
    (code / "scripts").mkdir(parents=True)
    data = tmp_path / "code" / "deploy-data-tree"      # 名字刻意不叫 trade-data, 隔离候选 A/B
    data.mkdir()
    (data / "scripts").symlink_to(code / "scripts")
    want = _make_db(data / "data" / "sentiment.db")
    _point_roots(monkeypatch, code, data)
    assert app_db.resolve_db_path() == want


def test_scenario2_import_via_code_tree_two_tree_mac(tmp_path, monkeypatch):
    """场景 2(经 C 导入, mac 双仓):兄弟 trade-data 存在 → D, 逐字不变。"""
    code, data = _mk_dual(tmp_path)
    want = _make_db(data / "data" / "sentiment.db")
    (code / "data").mkdir()                            # 代码仓里没有库(或旧镜像), 不得被选中
    _point_roots(monkeypatch, code, code)
    assert app_db.resolve_db_path() == want


def test_scenario3_import_via_code_tree_single_repo(tmp_path, monkeypatch):
    """场景 3(经 C 导入, 单仓无 D):回退代码根本身, 逐字不变。"""
    solo = tmp_path / "solo"
    (solo / "scripts").mkdir(parents=True)
    want = _make_db(solo / "data" / "sentiment.db")
    _point_roots(monkeypatch, solo, solo)
    assert app_db.resolve_db_path() == want


# ── 场景 4:env REPO=C 错配 → 响亮失败(与批1同文案) ─────────────────────────────

def test_scenario4_env_repo_code_tree_raises(tmp_path, monkeypatch):
    """场景 4:env REPO=C + 独立 D → SystemExit(不再静默读 C 的陈旧库)。"""
    code, data = _mk_dual(tmp_path)
    _make_db(data / "data" / "sentiment.db")          # 即便 D 有健康库也必须报错
    _point_roots(monkeypatch, code, code)
    monkeypatch.setattr(pick_repo, "MAIN_REPO", data)  # 模块常量 import 时求值, 显式指向本布局
    monkeypatch.setenv("REPO", str(code))
    monkeypatch.setenv("GIT_REPO", str(code))
    fired: list[str] = []
    monkeypatch.setattr(pick_repo, "_alert_guard_blocked", lambda m: fired.append(m))

    with pytest.raises(SystemExit) as ei_app:
        app_db.resolve_db_path()
    with pytest.raises(SystemExit) as ei_pick:
        pick_repo.data_root()
    assert str(ei_app.value) == str(ei_pick.value), "app.db 与 pick_repo 必须是同一条错配语义"
    assert "解析到 git 仓" in str(ei_app.value) and "而非部署源树" in str(ei_app.value)
    assert fired, "守卫阻断必须走告警路径(本用例记录, 不发真实告警)"


# ── 场景 5:TRADE_SENTIMENT_DB 语义不变 ─────────────────────────────────────────

def test_scenario5_trade_sentiment_db_explicit_wins(tmp_path, monkeypatch):
    """场景 5:显式 TRADE_SENTIMENT_DB 最高优先, 即使数据根另有健康库。"""
    code, data = _mk_dual(tmp_path)
    _make_db(data / "data" / "sentiment.db")
    _point_roots(monkeypatch, code, code)
    explicit = _make_db(tmp_path / "explicit" / "sentiment.db")
    monkeypatch.setenv("TRADE_SENTIMENT_DB", str(explicit))
    assert app_db.resolve_db_path() == explicit


def test_scenario5_trade_sentiment_db_invalid_raises(tmp_path, monkeypatch):
    """场景 5:显式指定无效/0 字节 → 直接报错, 绝不静默回退别的库。"""
    code, data = _mk_dual(tmp_path)
    _make_db(data / "data" / "sentiment.db")
    _point_roots(monkeypatch, code, code)

    monkeypatch.setenv("TRADE_SENTIMENT_DB", str(tmp_path / "nope" / "sentiment.db"))
    with pytest.raises(SystemExit) as ei:
        app_db.resolve_db_path()
    assert "不会创建空库" in str(ei.value)

    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    monkeypatch.setenv("TRADE_SENTIMENT_DB", str(empty))
    with pytest.raises(SystemExit) as ei2:
        app_db.resolve_db_path()
    assert "0 字节" in str(ei2.value)
    assert empty.stat().st_size == 0, "报错路径不得写入/建库(#335)"


# ── 场景 6:monkeypatch DB_PATH 语义不变 ───────────────────────────────────────

def test_scenario6_db_path_monkeypatch_respected_not_cached(tmp_path, monkeypatch):
    """场景 6:显式改写 DB_PATH 时尊重其值、不走阶梯、不写模块级缓存。"""
    code, data = _mk_dual(tmp_path)
    _make_db(data / "data" / "sentiment.db")
    _point_roots(monkeypatch, code, code)
    mine = _make_db(tmp_path / "fixture.db")
    monkeypatch.setattr(app_db, "DB_PATH", mine)
    assert app_db.resolve_db_path() == mine
    assert app_db._resolved_db_path is None, "DB_PATH 覆盖口不得被缓存锁定"


def test_scenario6_get_conn_honors_db_path(tmp_path, monkeypatch):
    """场景 6 延伸:get_conn 在 DB_PATH 覆盖口上建表迁移(既有测试 fixture 用法)。"""
    mine = tmp_path / "fixture.db"
    monkeypatch.setattr(app_db, "DB_PATH", mine)
    monkeypatch.setattr(app_db, "_schema_ensured", False)
    conn = app_db.get_conn()
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert {"daily_metric", "index_daily", "intraday_snapshot"} <= tables
    assert app_db.DB_PATH == mine


# ── 跨实现一致性 + 「不是第二份实现」守卫 ───────────────────────────────────────

@pytest.mark.parametrize("layout", ["candidate_a", "sibling", "single"])
def test_cross_implementation_consistency(tmp_path, monkeypatch, layout):
    """同组 env/布局下: app.db 解析结果 == pick_repo.sentiment_db()(同一权威源)。"""
    if layout == "candidate_a":
        code = tmp_path / "code" / "trade"
        (code / "scripts").mkdir(parents=True)
        data = tmp_path / "code" / "deploy-data-tree"
        data.mkdir()
        (data / "scripts").symlink_to(code / "scripts")
        _point_roots(monkeypatch, code, data)
    elif layout == "sibling":
        code, data = _mk_dual(tmp_path)
        _point_roots(monkeypatch, code, code)
    else:
        data = tmp_path / "solo"
        (data / "scripts").mkdir(parents=True)
        _point_roots(monkeypatch, data, data)
    _make_db(data / "data" / "sentiment.db")
    assert app_db.resolve_db_path() == pick_repo.sentiment_db() == data / "data" / "sentiment.db"


def test_app_db_delegates_to_pick_repo_not_reimplemented():
    """§2.2 边界: 不在 app/db.py 重新实现派生算法 —— 函数必须是同一对象, 源码无自解析。"""
    assert app_db.data_root is pick_repo.data_root
    assert app_db.code_root is pick_repo.code_root
    src = Path(app_db.__file__).resolve().read_text(encoding="utf-8")
    assert "from pick_repo import" in src
    assert "_HERE" not in src, "旧自解析锚必须删除, 不得残留"
    assert "_CODE_ROOT = Path(__file__).resolve()" in src, "_CODE_ROOT 必须 resolve 折叠 symlink"
    assert "_db_candidates" in src, "设计允许保留 _db_candidates 名(内部只调 data_root)"
    # 哨兵保留调用树视角是刻意设计: app/backfill_lianban.py:543 用 realpath(DB_PATH)
    # 做「生产主库」护栏, 若改成 resolve 视角, 云上经 symlink 导入时护栏会对真实主库失灵。
    assert "_DEFAULT_DB_PATH = Path(__file__).absolute()" in src, "DB_PATH 哨兵视角不得改"


def test_missing_db_lists_data_root_and_refuses_empty(tmp_path, monkeypatch):
    """全都不存在 → SystemExit 明说缺库 + 列出 data_root 候选 + 不建空库(#335)。"""
    code, data = _mk_dual(tmp_path)
    _point_roots(monkeypatch, code, code)              # data/data/sentiment.db 不存在
    with pytest.raises(SystemExit) as ei:
        app_db.resolve_db_path()
    msg = str(ei.value)
    assert str(data / "data" / "sentiment.db") in msg
    assert "拒绝静默创建 0 字节空库" in msg
    assert not (data / "data" / "sentiment.db").exists(), "报错路径不得建空库"

    empty = data / "data" / "sentiment.db"
    empty.parent.mkdir(parents=True, exist_ok=True)
    empty.write_bytes(b"")                              # 0 字节残骸 → 仍视为缺库
    with pytest.raises(SystemExit) as ei2:
        app_db.resolve_db_path()
    assert "0 字节空库" in str(ei2.value)


# ── 两 PYTHONPATH(数据树 / 代码仓)导入一致性 ─────────────────────────────────

def _stage_code_tree(root: Path) -> Path:
    """把真实 code 树的最小副本落到 tmp(CODE_ROOT 取决于文件物理位置,不能用 symlink)。"""
    code = root / "code" / "trade"
    (code / "app").mkdir(parents=True)
    (code / "scripts").mkdir()
    shutil.copy2(REPO / "app" / "__init__.py", code / "app" / "__init__.py")
    shutil.copy2(REPO / "app" / "db.py", code / "app" / "db.py")
    shutil.copy2(REPO / "scripts" / "pick_repo.py", code / "scripts" / "pick_repo.py")
    return code


def _run_resolve(pythonpath: Path, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """零 env REPO 起子进程解析(必须靠布局推导,而不是 env 命中)。"""
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONPATH", "TRADE_SENTIMENT_DB", "REPO", "GIT_REPO", "MAIN_REPO")}
    env["PYTHONPATH"] = str(pythonpath)
    env.update(env_extra or {})
    return subprocess.run(
        [sys.executable, "-c", "from app.db import resolve_db_path;print(resolve_db_path())"],
        cwd=str(pythonpath), env=env, capture_output=True, text=True, timeout=60,
    )


def test_two_pythonpaths_resolve_identically(tmp_path):
    """证据用例 2(强化版, P2-2): 经数据树(D)与经代码仓(C)导入必须同解。

    判别力:代码仓 C 里另放一个「陈旧镜像」库;旧版 app.db 经 C 导入会选中 C/data/sentiment.db
    (旧代码上本用例必红),新版一律委托 data_root() → 兄弟 trade-data(D) ⇒ 两侧均 D。
    """
    code = _stage_code_tree(tmp_path)
    data = code.parent / "trade-data"          # 兄弟布局(候选 B, 与 mac/云上同形)
    (data / "data").mkdir(parents=True)
    want = _make_db(data / "data" / "sentiment.db")
    stale = _make_db(code / "data" / "sentiment.db")   # 代码仓陈旧镜像, 不得被选中
    (data / "app").symlink_to(code / "app")            # 真实数据树布局: app/scripts 软链回代码仓
    (data / "scripts").symlink_to(code / "scripts")

    via_code = _run_resolve(code)
    via_data = _run_resolve(data)
    assert via_code.returncode == 0, via_code.stderr
    assert via_data.returncode == 0, via_data.stderr
    assert Path(via_code.stdout.strip()) == Path(via_data.stdout.strip()) == want
    assert Path(via_code.stdout.strip()) != stale, "不得回退读代码仓陈旧库"

    # 非兄弟命名(候选 A)布局:新版两条导入路径必须给「同一个答案」——同 rc + 同一报错。
    # 旧版经数据树会静默选中 altdata、经代码仓则另一条结果(本断言在旧代码上必红)。
    root2 = tmp_path / "alt-root"        # 独立布局: 无兄弟 trade-data, 排除候选 B 掩蔽
    code2 = _stage_code_tree(root2)
    alt = code2.parent / "altdata"
    (alt / "data").mkdir(parents=True)
    _make_db(alt / "data" / "sentiment.db")
    (alt / "app").symlink_to(code2 / "app")
    (alt / "scripts").symlink_to(code2 / "scripts")
    alt_via_code = _run_resolve(code2)
    alt_via_data = _run_resolve(alt)
    assert alt_via_code.returncode == alt_via_data.returncode != 0, (
        "非兄弟布局两条导入路径必须同解(新版 = 同一条响亮失败)"
    )
    assert alt_via_code.stderr == alt_via_data.stderr


def test_non_sibling_data_tree_needs_explicit_repo_env(tmp_path):
    """P2-1 声明用例: 数据树非兄弟命名(候选 A 经 symlink)时 app.db 不可达, 须显式 env REPO。

    原因: app.db 用 resolve 后的 `_CODE_ROOT` 定位 scripts, pick_repo.INVOKED_ROOT 恒 = 代码根,
    候选 A(symlink 布局)不会触发。现网无活影响: 云上 D=trade-data、mac D=trade-data, 均与
    C 兄弟 ⇒ 候选 B 命中; 只有「改名/异地挂载/临时副本」这类布局才需显式 REPO(设计 §2.2 批2
    审查 P2-1 已登记)。本用例把该边界行为写死, 防将来误以为候选 A 仍可用。
    """
    code = _stage_code_tree(tmp_path)
    data = code.parent / "altdata"               # 刻意不叫 trade-data: 候选 B 不成立
    (data / "data").mkdir(parents=True)
    want = _make_db(data / "data" / "sentiment.db")
    (data / "app").symlink_to(code / "app")
    (data / "scripts").symlink_to(code / "scripts")

    no_env = _run_resolve(data)
    assert no_env.returncode != 0, "非兄弟布局无 env 时新版应响亮失败(不静默读代码根)"
    assert "找不到 sentiment.db" in no_env.stderr

    with_env = _run_resolve(data, {"REPO": str(data)})
    assert with_env.returncode == 0, with_env.stderr
    assert Path(with_env.stdout.strip()) == want, "显式 env REPO 必须恢复候选 A 语义"
