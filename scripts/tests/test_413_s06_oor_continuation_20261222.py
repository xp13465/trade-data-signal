# -*- coding: utf-8 -*-
"""#413(2026-12-22) S06 超覆盖兜底=快照最新口径延续 机检(pytest 包装)。

为什么放在 pytest(而不是只做一次性自测)
  · 12-21 病灶: 快照仍 12-18 版时当日信号走 off_base(new14) 兜底, 与当晚快照重生(基座 a9)定档分叉
    =「看到可买」与「仿真买」两套口径(用户拍板「不能出来2套口径 要无论什么场景统一固化」)。
    改的是 common.js 判定单源 _tdsS06BaseForDate, 一旦延续逻辑被重构/回退成 off_base 静态兜底,
    病灶复发且无提示 —— 必须有回归守卫。
  · 一致性对象(§22): 首页判定链/仿真弹窗/lab 凯利/overfit 监控/AI 认可度第 8 票全部消费同一函数,
    判定单源一处改, 本测试锁死该单源语义即可守住全部展示位。

覆盖
  ① node 行为机检(scripts/tests/s06_oor_continuation_check.mjs, vm 沙箱跑 common.js 真实切片):
     超覆盖延续 current.mode / 外推键集==末行键集 / 三级退化链 / 覆盖期前 off_base 旧行为 / 不回归用例;
     真实快照层(gitignored)缺失时 node 端打印 SKIP-REAL 跳过、合成层仍全跑(CI 形态, skip 可见非假绿)。
  ② 源码形状守卫(python, 无 node 依赖):
     a) common.js 判定层保留「> coverage_end → _tdsS06ContinuationBaseId」延续分支(防回退成 off_base 静态兜底);
     b) 超覆盖分支不再直接返回 off_base(旧病灶形态)——「off_base 仍作为退化链末级」与「直接静态兜底」并存
        故 b 断言旧病灶代码形态(无条件的 out_of_range 直返 off_base)不复活;
     c) P2 可见提示文案在 app.js 在位(「快照最新一天的口径」延续提示, 防只留内部计数);
     d) parity 沙箱切片清单含 _tdsS06ContinuationBaseId(check_posrating_parity.mjs 缺它会 ReferenceError)。
"""
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).absolute().parent.parent.parent
NODE_CHECK = ROOT / "scripts" / "tests" / "s06_oor_continuation_check.mjs"
NODE_OV_CHECK = ROOT / "scripts" / "tests" / "s06_oor_overfit_layer_check.mjs"
COMMON_JS = ROOT / "static-site" / "common.js"
APP_JS = ROOT / "static-site" / "app.js"
PARITY_MJS = ROOT / "scripts" / "check_posrating_parity.mjs"


def test_f1_overfit_layer_machine_check():
    """F1(审查返修) app.js overfit 聚合层机检: contBaseId=legacy 时不崩且按延续/bad_mode 键集过滤。

    病灶: _ovBidList 纳入延续基座后 s6Sets 容器仍只初始化 {a9,new14} → legacy 时 TypeError
    被函数尾 catch 吞成 return null → overfit 卡静默回退老 bank。判别力已实测: 还原病灶代码时
    T1a-T2 全红(返回 null)。"""
    r = subprocess.run(["node", str(NODE_OV_CHECK)], capture_output=True, text=True,
                       cwd=str(ROOT), timeout=60)
    assert r.returncode == 0, "overfit 层机检失败:\n" + r.stdout + r.stderr
    assert "ALLPASS" in r.stdout, r.stdout
    assert "T1a" in r.stdout and "T2" in r.stdout, "overfit 层断言未执行:\n" + r.stdout


def test_app_js_s6sets_container_fallback_shape():
    """F1 源码形状守卫: _ovAggregateRecent 组集循环必须有 s6Sets[bid] 容器兜底建位(防回归复发)。"""
    src = APP_JS.read_text(encoding="utf-8")
    m = re.search(r"function _ovAggregateRecent\([\s\S]*?\} catch \(e\) \{ return null; \}", src)
    assert m, "app.js 找不到 _ovAggregateRecent 函数体"
    body = m.group(0)
    assert "s6Sets[bid] = s6Sets[bid] || {}" in body, \
        "组集循环缺容器兜底建位(legacy 延续基座会 TypeError 被吞成 return null, F1 回归)"


def test_node_behavior_machine_check():
    """① vm 沙箱跑 common.js 真实切片的行为机检(合成层全断言, 真实快照层缺失时 node 端 SKIP-REAL)。"""
    r = subprocess.run(["node", str(NODE_CHECK)], capture_output=True, text=True,
                       cwd=str(ROOT), timeout=60)
    assert r.returncode == 0, "s06 超覆盖延续机检失败:\n" + r.stdout + r.stderr
    assert "ALLPASS" in r.stdout, r.stdout
    # 合成层必须真跑(不许被整层跳过)
    assert "A2 filters" in r.stdout and "A7c" in r.stdout, "合成层断言未执行:\n" + r.stdout


def test_common_js_continuation_branch_shape():
    """②a/②b 判定单源形状: > coverage_end 走延续; 旧病灶形态(无条件直返 off_base)不复活。"""
    src = COMMON_JS.read_text(encoding="utf-8")
    m = re.search(r"function _tdsS06BaseForDate\(dateStr\) \{[\s\S]*?\n\}", src)
    assert m, "common.js 找不到 _tdsS06BaseForDate 函数体"
    body = m.group(0)
    assert "if (ce && nd > ce) return { ok: true, base: _tdsS06ContinuationBaseId(), reason: \"out_of_range_fallback\" }" in body, \
        "超覆盖(> coverage_end)分支必须走 _tdsS06ContinuationBaseId 延续(#413 口径统一)"
    # 旧病灶形态 = out_of_range 分支不问方向一律直返 off_base; 现代码里 off_base 只允许出现在
    # 「覆盖期之前(早于 coverage_start)」分支(§23.7 历史口径)与 _tdsS06ContinuationBaseId 退化链末级。
    assert re.search(r"if \(ce && nd > ce\)[^\n]*_tdsS06ContinuationBaseId\(\)", body), "超覆盖分支未调用延续函数"
    assert "return { ok: true, base: _tdsS06State.off_base, reason: \"out_of_range_fallback\" };  // 覆盖期之前" in body, \
        "off_base 直返仅允许出现在「覆盖期之前」旧行为分支(注释锚定)"
    # 延续函数存在且三级退化链在位
    m2 = re.search(r"function _tdsS06ContinuationBaseId\(\) \{[\s\S]*?\n\}", src)
    assert m2, "common.js 缺 _tdsS06ContinuationBaseId"
    assert "off_base" in m2.group(0), "退化链末级必须是 off_base fail-safe(不白屏不崩)"


def test_app_js_visible_fallback_note_present():
    """②c P2 可见提示: 超覆盖兜底激活时用户可见「快照最新口径延续」文案, 不许只剩内部计数。"""
    src = APP_JS.read_text(encoding="utf-8")
    assert "快照还没更新到那天" in src, "app.js 缺超覆盖白话提示(信号日超出快照覆盖)"
    assert "延续过滤" in src, "app.js 缺「延续过滤」口径提示(#413)"
    assert src.count("contBaseName") >= 3, "app.js 至少 3 处展示位(首页状态槽/overfit 卡/仿真弹窗)应动态取延续基座名"


def test_parity_sandbox_slices_continuation_helper():
    """②d parity 沙箱切片清单防漏: _tdsS06ContinuationBaseId 未入清单会在 vm 沙箱 ReferenceError。"""
    src = PARITY_MJS.read_text(encoding="utf-8")
    assert "_tdsS06ContinuationBaseId" in src, \
        "check_posrating_parity.mjs 切片清单缺 _tdsS06ContinuationBaseId(沙箱会 ReferenceError)"
