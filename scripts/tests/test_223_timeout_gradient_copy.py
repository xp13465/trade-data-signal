# -*- coding: utf-8 -*-
"""test_223_timeout_gradient_copy.py — #217④ 告警文案订正 + #223 超时梯度自测。

CI 挂载: 位于 `scripts/tests/` ⇒ 被 CI 门禁 ⑧(`python3 -m pytest -q scripts/tests/`)收集。
(2026-10-06 从 `scripts/test_223_timeout_gradient_copy.py` **移入**本目录; 仓根 `scripts/test_*.py`
 历来不被 CI 收集 ⇒ 留在那里等于没有回归守卫。移动时**逐条保留全部断言**, 未削弱任何一条。)

覆盖:
  [A] ③ fapi_bj_width_export.py 的 R2 上传超时守卫(_r2_upload_timeout)行为 + 回归守卫
  [B] ③ 调用点确实使用守卫值(静态文本)
  [C] ① / ② / nextday_gap_check 的超时契约值(② 已随 #223② 300→480; ①/gap_check 未改值)
  [D] A) 文案:AST 抽 notify.send 正文并真渲染，校验本轮事实与待核边界
  [E] A) 判别逻辑与阈值(D:>50) / dedup key / subject 未动

⚠️ 为什么所有抽取都在**测试函数体内**(不在模块级)
  本目录 conftest §④ 记载过一条 P0: 任一测试文件**收集期**抛异常 ⇒ pytest INTERNALERROR
  ⇒ 本目录**全部用例一条都不跑**(不是只挂一个文件)。故本文件模块级只定义纯函数/常量,
  `ast.parse` / `exec` / 读源文件全部放进 test 函数体内 —— 将来源文件改形状(如函数改名),
  失败被隔离成本用例 FAIL, 不炸整个门禁。

§18 L50(探针一律 static-only)
  本测试**不 import** 任何业务模块: `upload_r2.py` / `fapi_bj_width_export.py` 模块级会读
  config/DB 并 `sys.path` 注入, 故改用 **AST 抽节点 → compile → exec/eval**(只 `os`/`print`
  入 ns)。**未 source/exec 任何业务脚本主体**(L50 事故正是 harness 真跑了 `fapi_daily_syn.sh`,
  本文件连 `.sh` 都不打开)。

§18 L48(通知类脚本先打桩)
  本测试**结构上不可能外发**: 全程不 import、不调用 `notify`; 两条正文用 `eval` 渲染在沙箱
  ns(`__builtins__={}`)里。零网络、零 subprocess、零 R2、零文件写入(只 read_text)。
  另: 本文件不碰 `sys.modules` / 不挂真实 `notify.send` 陷阱 ⇒ 无跨用例会话污染(无需 finally 还原块)。

跑法:
  python3 -m pytest -q scripts/tests/test_223_timeout_gradient_copy.py   # CI 口径
  python3 scripts/tests/test_223_timeout_gradient_copy.py                # 人工直跑(打印明细)
"""
import ast
import io
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]          # scripts/tests -> scripts -> 仓库根
F_FAPI = ROOT / "scripts" / "fapi_bj_width_export.py"
F_UPLOAD = ROOT / "scripts" / "upload_r2.py"
MIN_ASSERTIONS = 33                                 # 断言下限(防收集/执行异常导致的假绿)


def _src(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def _extract_guard():
    """从 fapi_bj_width_export.py 抽「守卫常量 + _r2_upload_timeout」并 exec 成可调用对象。

    只 compile 这两个节点, 不 import 模块(模块级 `import export as exp` 会读 config/DB)。
    """
    tree = ast.parse(_src(F_FAPI))
    want = {"_R2_UPLOAD_TIMEOUT", "_R2_UPLOAD_TIMEOUT_MARGIN"}
    nodes = [n for n in tree.body
             if (isinstance(n, ast.Assign)
                 and any(getattr(t, "id", "") in want for t in n.targets))
             or (isinstance(n, ast.FunctionDef) and n.name == "_r2_upload_timeout")]
    if not nodes:
        raise AssertionError("fapi_bj_width_export.py 未找到 _r2_upload_timeout / 常量, "
                            "守卫是否被删?")
    ns = {"os": os, "print": print}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(F_FAPI), "exec"), ns)
    return ns


def _render_alert_bodies():
    """AST 抽两条 notify.send 的 (subject, 正文) 并真渲染(沙箱 ns, 无 builtins)。"""
    ut = ast.parse(_src(F_UPLOAD))
    found = {}
    for n in ast.walk(ut):
        if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "send":
            try:
                subj = ast.literal_eval(n.args[0])
            except Exception:
                continue
            # #462 修④(2026-12-29): mass 标题改「疑似上传未生效」(旧「异源覆盖」两关键词都认,
            # 兼容旧版源码回放); 修② 新增的「补传后仍有不一致」残留告警单独归 residual 类。
            if isinstance(subj, str) and "补传后仍有不一致" in subj:
                found["residual"] = (subj, n.args[1])
            elif isinstance(subj, str) and ("异源覆盖" in subj or "疑似上传未生效" in subj
                                         or "独立上传链产物" in subj):
                found["mass" if ("异源覆盖" in subj or "疑似上传未生效" in subj) else "stale"] = (subj, n.args[1])
    env = {"total_mismatch_found": 131, "repaired_total": 130, "full": False,
           "stale_standalone_names": ["data/boot.json", "data/hk-1y.json", "data/hk-3m.json", "data/hk-6m.json"],
           "_fmt_name_list": lambda xs: ", ".join(xs),
           # 2026-10-11 降噪②: 脱节告警正文新增规模/判据字段(本渲染 env 补上)
           "_stale_count": 4, "stale_standalone_bytes": 4096, "_stale_consecutive": 16,
           "_reason": "连续多轮脱节",
           # #397(2026-12-19): 脱节告警正文新增「时窗错位透明段」(gated 非空才拼, 此处给空集)
           "gated_standalone_names": [],
           "_STALE_ALERT_COUNT_THRESHOLD": 3, "_STALE_ALERT_BYTES_THRESHOLD": 1048576,
           "_STALE_ALERT_CONSECUTIVE_THRESHOLD": 3,
           # #462 修②(2026-12-29): 残留告警正文 env(len + 残留键名单样本)
           "len": len, "post_repair_residual": ["lab/lab_a.json", "lab/lab_b.json"]}
    out = {}
    for k, (subj, body_node) in found.items():
        body = eval(compile(ast.Expression(body_node), str(F_UPLOAD), "eval"),
                    {"__builtins__": {}}, env)
        out[k] = (subj, body)
    return out


# ── 断言计数器(仅本用例内部使用, 无全局副作用)─────────────────────────────
class _Ck:
    def __init__(self):
        self.p = self.f = 0

    def __call__(self, ok, name, extra=""):
        if ok:
            self.p += 1
            print(f"  PASS  {name}")
        else:
            self.f += 1
            print(f"  FAIL  {name} {extra}")


def test_223_timeout_gradient_and_copy():
    ck = _Ck()

    # ── 1. 抽 fapi 守卫(见模块 docstring: 抽取在函数体内, 不炸收集期)───────────
    ns = _extract_guard()
    guard = ns["_r2_upload_timeout"]
    print(f"[抽取] _R2_UPLOAD_TIMEOUT={ns['_R2_UPLOAD_TIMEOUT']} "
          f"MARGIN={ns['_R2_UPLOAD_TIMEOUT_MARGIN']}")

    def run(env):
        old = os.environ.get("R2_UPLOAD_HTTP_TIMEOUT")
        if env is None:
            os.environ.pop("R2_UPLOAD_HTTP_TIMEOUT", None)
        else:
            os.environ["R2_UPLOAD_HTTP_TIMEOUT"] = env
        buf = io.StringIO()
        try:
            with redirect_stdout(buf):
                v = guard()
        finally:
            if old is None:
                os.environ.pop("R2_UPLOAD_HTTP_TIMEOUT", None)
            else:
                os.environ["R2_UPLOAD_HTTP_TIMEOUT"] = old
        return v, buf.getvalue()

    print("\n[A] ③ fapi 守卫行为")
    v, o = run(None)
    ck(v == 900 and "⚠" not in o, "默认(无 env, 内层30): 900 且静默", f"v={v} o={o!r}")
    v, o = run("600")
    ck(v == 900 and "⚠" not in o, "云上(内层600): 900 且静默(内层+300)", f"v={v} o={o!r}")
    v, o = run("abc")
    ck(v == 900 and "⚠" not in o, "非法 env → 回落 30: 900 且静默", f"v={v} o={o!r}")
    v, o = run("900")
    ck(v == 1200 and "⚠" in o, "内层900 ⇒ 零梯度: 抬到1200+警告", f"v={v} o={o!r}")
    for bad in (600, 300, 120):
        ns["_R2_UPLOAD_TIMEOUT"] = bad
        v, o = run("600")
        ck(v == 900 and "⚠" in o, f"回归守卫: 外层被调到 {bad} ⇒ 自动抬到 900+警告",
           f"v={v} o={o!r}")
    ns["_R2_UPLOAD_TIMEOUT"] = 900

    print("\n[B] ③ 调用点确实用守卫值(静态)")
    s = _src(F_FAPI)
    ck("_to = _r2_upload_timeout()" in s, "调用点取 _to = _r2_upload_timeout()")
    ck("timeout=_to" in s, "subprocess.run 用 timeout=_to")
    ck("timeout=600" not in s, "旧硬编码 timeout=600 已消失")
    ck("超时({_to}s)" in s, "超时消息带动态值")
    ck("✗ upload-data-files 超时(600s)" not in s, "旧硬编码消息已消失")

    print("\n[C] ① / ② / gap_check 契约值(② 已随 #223② 300→480; ①/gap_check 未改值)")
    # 2026-12-03 F1: ② 的批量超时由字面 `timeout=480` 改为常量 `_R2_BATCH_TIMEOUT_S = 480`
    # + `min(常量, stage 剩余)` 夹紧(只会更小, 不会越过 600s 外墙)。契约值仍是 480。
    contracts = (
        (ROOT / "scripts" / "gen_daily_brief.py", ("timeout=120",)),
        (ROOT / "scripts" / "nextday_plan_generator.py",
         ("_R2_BATCH_TIMEOUT_S = 480", "timeout=_batch_timeout")),
        (ROOT / "scripts" / "nextday_gap_check.py", ("timeout=300",)),
    )
    for f, olds in contracts:
        t = _src(f)
        for old in olds:
            ck(old in t, f"{f.name}: {old} 契约值在位")
        ck("#223" in t, f"{f.name}: 已加 #223 结构性注释")

    print("\n[D] A) 文案:AST 抽 notify.send 正文 + 真渲染")
    bodies = _render_alert_bodies()
    # #462(2026-12-29): 新增 residual(补传后复验残留)告警点, 共三处
    ck(set(bodies) == {"mass", "stale", "residual"}, "三处 notify.send 均定位到", f"{set(bodies)}")
    for k in ("mass", "stale", "residual"):
        subj, body = bodies[k]
        print(f"\n--- [{k}] subject: {subj}\n--- [{k}] body:\n{body}\n")
        # 2026-11-06 用户新要求：当前事实替代固定10月案例，未证来源不作双因定性。
        # 保留原4+4条文案判别；A/B/C/E的超时、阈值、key/subject断言不变。
        if k == "mass":
            ck("本轮待核查 131 个 key" in body and "成功 130 个" in body,
               "mass: 当前检查/补传计数分别动态带出")
            ck("114" not in body and "10-04" not in body and "不可逐字考" not in body,
               "mass: 当前正文不混历史114/10月案例")
            ck("平日增量/抽样对账" in body and "周日全量对账" not in body,
               "mass: 模式来自本轮full=False，不默认解释为周日可忽略")
            ck("未按原因拆分" in body and "覆盖来源待验" in body and "尚不能确认异源覆盖" in body,
               "mass: 保留异常判别，来源及缺失原因不冒充已确认")
        elif k == "residual":
            # #462 修②(2026-12-29): 残留告警正文判别
            ck("以下 2 个 key 仍与本地指纹不一致" in body,
               "residual: 残留计数动态带出")
            ck("lab/lab_a.json" in body and "lab/lab_b.json" in body,
               "residual: 正文为本轮实际残留对象")
            ck("疑似上传未生效" in body and "r2-channel-rca-20261229.md" in body,
               "residual: 带中性定性与 RCA 反查锚点")
            ck("下轮对账会再次补传+复验" in body,
               "residual: 写明自愈路径与人工排查边界")
        else:
            ck(all(obj in body for obj in ("data/boot.json", "data/hk-1y.json", "data/hk-3m.json", "data/hk-6m.json")),
               "stale: 正文为本轮实际四个对象")
            ck("台账实有池" not in body and "a-stock-" not in body and "news_digest 家族" not in body,
               "stale: 不再用固定示例池代替当前对象")
            ck("连续第 16 轮" in body and "原因待核" in body,
               "stale: 明示真实连续轮数与待核状态，不弱化持续异常")
            ck("不能证明属于设计内无需处置" in body and "连续 16 轮仍需排查" in body
               and "补传不替代源头修复" in body,
               "stale: 不作未经证据的双因定性，保留源头排查要求")

    print("\n[E] A) 判别逻辑/阈值未动(静态)")
    u = _src(F_UPLOAD)
    ck("total_mismatch_found > 50" in u, "mass 阈值 >50 未动")
    ck('_dedup_key = "verify_r2_mass_mismatch"' in u, "mass dedup key 未动")
    ck('_dedup_key = "verify_r2_standalone_stale"' in u, "stale dedup key 未动")
    ck('"[告警] 独立上传链产物与 R2 脱节(verify-r2 兜底补传)"' in u, "stale subject 未动")
    ck('"[告警] verify-r2 大量不一致(R2 内容与本地指纹不一致, 疑似上传未生效)"' in u,
       "mass subject 未动(#462 修④ 标题已换, 换后的字面量在此守卫)")
    ck("notify.update_dedup(_dedup_key)" in u, "dedup 写回未动")

    print(f"\n===== 汇总: PASS={ck.p} FAIL={ck.f} =====")
    assert ck.f == 0, f"#223/#217④ 自测 FAIL={ck.f}(明细见上方 stdout)"
    assert ck.p >= MIN_ASSERTIONS, (
        f"断言数仅 {ck.p}(下限 {MIN_ASSERTIONS}), 疑似收集/执行异常")
    print("ALL_PASS")


if __name__ == "__main__":
    try:
        test_223_timeout_gradient_and_copy()
    except AssertionError as e:
        print(f"\nSOME_FAIL: {e}")
        sys.exit(1)
    sys.exit(0)